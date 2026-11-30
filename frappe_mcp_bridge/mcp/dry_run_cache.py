"""Undo what a dry run wrote to the cache.

A dry run does the real work inside a savepoint and rolls the database back,
but Redis is not part of the transaction. A handler that writes a setting and
reads it again, `frappe.db.set_default` followed by `get_default` for example,
refills the cache with the value the rollback is about to discard. That value
then outlives the dry run: on doxira.frappe.cloud (2026-11-30) a dry run of the
project-membership switch left the site reading the switch as on while the
database still said off, until the live call made them agree.

`journal` records the key of every value written to the cache while a dry run
is open, and `invalidate` deletes those keys after the rollback, so the next
read reloads them from the database as it now stands. Deleting a cache key is
always safe: the cache only holds copies. On Frappe v16 the per-process
`client_cache` (where v16 keeps the defaults) writes through a Redis connection
of its own, not `frappe.cache`, so that connection is recorded too and its keys
are dropped from the process as well.

The keys are kept on `frappe.local`, so a dry run in one thread never sees
another thread's writes. The recording wrappers sit on the shared cache object
only while at least one dry run is open.
"""

import contextlib
import threading

import frappe

_LOCAL = "mcp_bridge_dry_run_cache_keys"

# The cache methods that store a value, and where their user / shared
# arguments sit when they are passed positionally (after the key).
_WRITERS = {
	# set_value(key, val, user=None, expires_in_sec=None, shared=False)
	"set_value": {"user": 1, "shared": 3},
	# hset(name, key, value, shared=False, ...)
	"hset": {"shared": 2},
	# lpush(key, value, user=None, shared=False) on v16; lpush(key, value) on v15
	"lpush": {"user": 1, "shared": 2},
	"rpush": {},
	# sadd(name, *values)
	"sadd": {},
}

_lock = threading.Lock()
_open = 0
_patched: list = []


def _argument(args, kwargs, name, position, default):
	if name in kwargs:
		return kwargs[name]
	if position is not None and len(args) > position:
		return args[position]
	return default


def _recorder(cache, method, positions):
	original = getattr(cache, method)

	def recorded(key, *args, **kwargs):
		keys = getattr(frappe.local, _LOCAL, None)
		if keys is not None:
			try:
				user = _argument(args, kwargs, "user", positions.get("user"), None)
				shared = _argument(args, kwargs, "shared", positions.get("shared"), False)
				keys.add(cache.make_key(key, user=user, shared=bool(shared)))
			except Exception:
				# A key that cannot be named cannot be undone; the write itself still goes ahead.
				pass
		return original(key, *args, **kwargs)

	return recorded


def _caches() -> list:
	"""The Redis wrappers values are written through: `frappe.cache`, and v16's client cache's own."""
	caches = [frappe.cache]
	client_cache = getattr(frappe, "client_cache", None)
	redis = getattr(client_cache, "redis", None)
	if redis is not None and redis is not frappe.cache:
		caches.append(redis)
	return [cache for cache in caches if cache is not None]


def _install():
	global _open, _patched
	with _lock:
		_open += 1
		if _patched:
			return
		_patched = _caches()
		for cache in _patched:
			for method, positions in _WRITERS.items():
				if hasattr(cache, method):
					setattr(cache, method, _recorder(cache, method, positions))


def _uninstall():
	global _open, _patched
	with _lock:
		_open -= 1
		if _open > 0:
			return
		for cache in _patched:
			for method in _WRITERS:
				# The wrappers are instance attributes over the class's own methods.
				cache.__dict__.pop(method, None)
		_patched = []


@contextlib.contextmanager
def journal():
	"""Record the cache keys written inside the block; yields the set of them."""
	keys = set()
	previous = getattr(frappe.local, _LOCAL, None)
	setattr(frappe.local, _LOCAL, keys)
	_install()
	try:
		yield keys
	finally:
		_uninstall()
		setattr(frappe.local, _LOCAL, previous)
		if previous is not None:
			# A dry run inside another: the outer one undoes these too.
			previous.update(keys)


def invalidate(keys) -> None:
	"""Delete ``keys`` (already full Redis keys) from Redis, the request and the process."""
	keys = [key for key in keys if key]
	if keys:
		try:
			frappe.cache.delete_value(keys, make_keys=False)
		except Exception:
			frappe.log_error(title="MCP Bridge: dry run could not clear cached values")
		client_cache = getattr(frappe, "client_cache", None)
		if client_cache is not None:
			for key in keys:
				with contextlib.suppress(Exception):
					client_cache.delete_value(key, shared=True)
	# Request-level copies of rows the rollback discarded.
	value_cache = getattr(frappe.db, "value_cache", None)
	if isinstance(value_cache, dict):
		value_cache.clear()
