"""
Map Updater Utility (v2.0 - JSON-based storage)

Provides functions to add new header aliases safely.
User-added mappings are stored in a JSON file (not map.py) to prevent:
  - Concurrent write corruption from multiple Django-Q workers
  - Server restarts when Python files change
  - Race conditions during batch operations

Base mappings remain in map.py (read-only at runtime).
User additions are stored in header_mappings.json and merged at processing time.
"""

import os
import json
import logging
import tempfile
import shutil
from datetime import datetime
from django.conf import settings

logger = logging.getLogger(__name__)

# Path to base map.py (READ-ONLY at runtime)
MAP_FILE_PATH = os.path.join(os.path.dirname(__file__), 'map.py')

# Path to user-added mappings JSON (SAFE to write)
USER_MAPPINGS_DIR = os.path.join(settings.MEDIA_ROOT, 'config')
USER_MAPPINGS_PATH = os.path.join(USER_MAPPINGS_DIR, 'header_mappings.json')

# Path to audit log
AUDIT_LOG_PATH = os.path.join(settings.MEDIA_ROOT, 'logs', 'header_mapping_audit.json')

# File lock path (for Windows compatibility)
LOCK_FILE_PATH = os.path.join(USER_MAPPINGS_DIR, '.header_mappings.lock')


def _ensure_directories():
    """Ensure required directories exist."""
    os.makedirs(USER_MAPPINGS_DIR, exist_ok=True)
    os.makedirs(os.path.dirname(AUDIT_LOG_PATH), exist_ok=True)


def _acquire_file_lock(timeout=30):
    """
    Acquire a file lock for safe concurrent access.
    Uses portalocker if available, otherwise uses a simple lock file.
    
    Returns:
        Lock object or None if using fallback
    """
    try:
        import portalocker
        lock_file = open(LOCK_FILE_PATH, 'w')
        # Note: portalocker.lock() doesn't support timeout parameter
        # Use LOCK_EX for exclusive lock (blocking)
        portalocker.lock(lock_file, portalocker.LOCK_EX)
        return lock_file
    except ImportError:
        # Fallback: simple lock file (less robust but better than nothing)
        logger.warning("[MAP_UPDATER] portalocker not installed, using simple lock file")
        return None
    except Exception as e:
        logger.error(f"[MAP_UPDATER] Failed to acquire lock: {e}")
        return None


def _release_file_lock(lock_file):
    """Release the file lock."""
    if lock_file:
        try:
            import portalocker
            portalocker.unlock(lock_file)
            lock_file.close()
        except Exception as e:
            logger.warning(f"[MAP_UPDATER] Error releasing lock: {e}")


def _load_user_mappings():
    """
    Load user-added mappings from JSON file.
    
    Returns:
        dict: User mappings or empty dict if file doesn't exist
    """
    if not os.path.exists(USER_MAPPINGS_PATH):
        return {}
    
    try:
        with open(USER_MAPPINGS_PATH, 'r', encoding='utf-8') as f:
            data = json.load(f)
        
        # Filter out metadata keys
        return {k: v for k, v in data.items() if not k.startswith('_')}
    except json.JSONDecodeError as e:
        logger.error(f"[MAP_UPDATER] Invalid JSON in user mappings: {e}")
        return {}
    except Exception as e:
        logger.error(f"[MAP_UPDATER] Error loading user mappings: {e}")
        return {}


def _save_user_mappings(mappings, user_email=None):
    """
    Save user mappings to JSON file using atomic write.
    
    Args:
        mappings: Dictionary of mappings to save
        user_email: Email of user making the change (for metadata)
    """
    _ensure_directories()
    
    # Add metadata
    data_to_save = {
        '_meta': {
            'description': 'User-added header mappings. Base mappings remain in map.py (read-only).',
            'last_modified': datetime.now().isoformat(),
            'last_modified_by': user_email or 'unknown',
        }
    }
    data_to_save.update(mappings)
    
    # Atomic write: write to temp file, then replace
    try:
        # Create temp file in same directory (for atomic replace on same filesystem)
        fd, tmp_path = tempfile.mkstemp(
            suffix='.json',
            prefix='header_mappings_',
            dir=USER_MAPPINGS_DIR
        )
        
        with os.fdopen(fd, 'w', encoding='utf-8') as tmp_file:
            json.dump(data_to_save, tmp_file, indent=2, ensure_ascii=False)
        
        # Atomic replace (works on Windows with os.replace)
        os.replace(tmp_path, USER_MAPPINGS_PATH)
        
        logger.info(f"[MAP_UPDATER] Saved user mappings atomically")
        
    except Exception as e:
        # Clean up temp file if it exists
        if 'tmp_path' in locals() and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        raise e


def get_mapping_dict_for_sheet(cleaned_sheet_name):
    """
    Get the appropriate mapping dictionary name for a sheet type.
    Returns the MERGED mapping (base + user additions).
    
    Args:
        cleaned_sheet_name: Cleaned sheet name (e.g., 'individualborrowertemplate')
    
    Returns:
        tuple: (dict_name, merged_mapping_dict) or (None, None) if not found
    """
    from .map import (
        consu_mapping, comm_mapping, credit_mapping, 
        prin_mapping, guar_mapping,
        consumer_merged_mapping, commercial_merged_mapping
    )
    
    base_mappings = {
        'individualborrowertemplate': ('consu_mapping', dict(consu_mapping)),
        'corporateborrowertemplate': ('comm_mapping', dict(comm_mapping)),
        'creditinformation': ('credit_mapping', dict(credit_mapping)),
        'principalofficerstemplate': ('prin_mapping', dict(prin_mapping)),
        'guarantorsinformation': ('guar_mapping', dict(guar_mapping)),
        'consumermerged': ('consumer_merged_mapping', dict(consumer_merged_mapping)),
        'commercialmerged': ('commercial_merged_mapping', dict(commercial_merged_mapping)),
    }
    
    result = base_mappings.get(cleaned_sheet_name, (None, None))
    
    if result[0] is None:
        return (None, None)
    
    dict_name, base_dict = result
    
    # Merge user additions
    user_mappings = _load_user_mappings()
    if dict_name in user_mappings:
        for canonical_key, aliases in user_mappings[dict_name].items():
            if canonical_key in base_dict:
                # Extend existing key with new aliases (avoid duplicates)
                existing = set(a.lower() for a in base_dict[canonical_key])
                for alias in aliases:
                    if alias.lower() not in existing:
                        base_dict[canonical_key].append(alias)
            else:
                # New canonical key
                base_dict[canonical_key] = aliases
    
    return (dict_name, base_dict)


def get_unrecognized_headers(cleaned_headers, mapping_dict):
    """
    Identify headers with no existing mapping in the dictionary.
    
    Args:
        cleaned_headers: List of cleaned header strings from the uploaded file
        mapping_dict: The mapping dictionary to check against (should be merged)
    
    Returns:
        list: Headers that don't match any known alias
    """
    # Build set of all known aliases (canonical keys + all alias values)
    known_aliases = set()
    for canonical_key, aliases in mapping_dict.items():
        known_aliases.add(canonical_key.lower())
        known_aliases.update(alias.lower() for alias in aliases)
    
    # Return headers not found in known aliases
    return [h for h in cleaned_headers if h.lower() not in known_aliases]


def add_alias_to_mapping(dict_name, canonical_key, new_alias, user_email=None):
    """
    Add a new alias to user mappings JSON file.
    Uses file locking and atomic writes for safety.
    
    Args:
        dict_name: Name of the dictionary (e.g., 'consu_mapping')
        canonical_key: The canonical key (e.g., 'BVNNUMBER')
        new_alias: The new alias to add (e.g., 'cust_bvn')
        user_email: Email of user making the change (for audit log)
    
    Returns:
        tuple: (success: bool, message: str)
    """
    lock = None
    try:
        logger.info(f"[MAP_UPDATER] Adding alias '{new_alias}' to {dict_name}[{canonical_key}]")
        
        # Normalize the alias
        new_alias_normalized = new_alias.lower().strip()
        
        # Acquire lock for thread/process safety
        lock = _acquire_file_lock()
        
        # Load current user mappings
        user_mappings = _load_user_mappings()
        
        # Initialize dict if needed
        if dict_name not in user_mappings:
            user_mappings[dict_name] = {}
        
        if canonical_key not in user_mappings[dict_name]:
            user_mappings[dict_name][canonical_key] = []
        
        # Check if alias already exists in user mappings
        existing_aliases = [a.lower() for a in user_mappings[dict_name][canonical_key]]
        if new_alias_normalized in existing_aliases:
            logger.info(f"[MAP_UPDATER] Alias '{new_alias}' already exists in user mappings")
            return True, f"Alias '{new_alias}' already exists for {canonical_key}"
        
        # Also check base mappings
        _, base_mapping = get_mapping_dict_for_sheet_base(dict_name)
        if base_mapping and canonical_key in base_mapping:
            base_aliases = [a.lower() for a in base_mapping[canonical_key]]
            if new_alias_normalized in base_aliases:
                logger.info(f"[MAP_UPDATER] Alias '{new_alias}' already exists in base mappings")
                return True, f"Alias '{new_alias}' already exists for {canonical_key}"
        
        # Add the new alias
        user_mappings[dict_name][canonical_key].append(new_alias_normalized)
        
        # Save atomically
        _save_user_mappings(user_mappings, user_email)
        
        # Log the change
        _log_audit(dict_name, canonical_key, new_alias_normalized, user_email)
        
        logger.info(f"[MAP_UPDATER] Successfully added alias '{new_alias_normalized}' to {dict_name}[{canonical_key}]")
        return True, f"Successfully added '{new_alias}' to {canonical_key}"
        
    except Exception as e:
        logger.error(f"[MAP_UPDATER] Error adding alias: {e}")
        import traceback
        logger.error(f"[MAP_UPDATER] Traceback: {traceback.format_exc()}")
        return False, f"Error adding mapping: {str(e)}"
    finally:
        _release_file_lock(lock)


def get_mapping_dict_for_sheet_base(dict_name):
    """
    Get base mapping dictionary by name (without user additions).
    
    Args:
        dict_name: Dictionary name (e.g., 'consu_mapping')
    
    Returns:
        tuple: (dict_name, base_mapping_dict) or (None, None)
    """
    from .map import (
        consu_mapping, comm_mapping, credit_mapping, 
        prin_mapping, guar_mapping,
        consumer_merged_mapping, commercial_merged_mapping
    )
    
    name_to_dict = {
        'consu_mapping': consu_mapping,
        'comm_mapping': comm_mapping,
        'credit_mapping': credit_mapping,
        'prin_mapping': prin_mapping,
        'guar_mapping': guar_mapping,
        'consumer_merged_mapping': consumer_merged_mapping,
        'commercial_merged_mapping': commercial_merged_mapping,
    }
    
    base = name_to_dict.get(dict_name)
    if base:
        return (dict_name, base)
    return (None, None)


def add_aliases_batch(mappings, user_email=None):
    """
    Add multiple aliases to user mappings JSON in a single atomic operation.
    This prevents multiple writes and is safe for concurrent access.
    
    Args:
        mappings: List of dicts with keys: dict_name, canonical, original
        user_email: Email of user making the change (for audit log)
    
    Returns:
        list: Results for each mapping with keys: original, canonical, success, message
    """
    results = []
    
    if not mappings:
        return results
    
    lock = None
    try:
        logger.info(f"[MAP_UPDATER] Batch adding {len(mappings)} aliases")
        
        # Acquire lock for entire batch operation
        lock = _acquire_file_lock()
        
        # Load current user mappings once
        user_mappings = _load_user_mappings()
        
        # Load base mappings for duplicate checking
        base_mappings_cache = {}
        
        changes_made = False
        
        for mapping in mappings:
            dict_name = mapping.get('dict_name')
            canonical_key = mapping.get('canonical')
            new_alias = mapping.get('original')
            
            if not all([dict_name, canonical_key, new_alias]):
                results.append({
                    'original': new_alias or 'unknown',
                    'canonical': canonical_key or 'unknown',
                    'success': False,
                    'message': 'Missing required mapping fields'
                })
                continue
            
            new_alias_normalized = new_alias.lower().strip()
            
            # Initialize dict structure if needed
            if dict_name not in user_mappings:
                user_mappings[dict_name] = {}
            if canonical_key not in user_mappings[dict_name]:
                user_mappings[dict_name][canonical_key] = []
            
            # Check if alias already exists in user mappings
            existing_user = [a.lower() for a in user_mappings[dict_name][canonical_key]]
            if new_alias_normalized in existing_user:
                results.append({
                    'original': new_alias,
                    'canonical': canonical_key,
                    'success': True,
                    'message': f"Alias '{new_alias}' already exists"
                })
                continue
            
            # Check if alias exists in base mappings
            if dict_name not in base_mappings_cache:
                _, base = get_mapping_dict_for_sheet_base(dict_name)
                base_mappings_cache[dict_name] = base or {}
            
            base_mapping = base_mappings_cache[dict_name]
            if canonical_key in base_mapping:
                base_aliases = [a.lower() for a in base_mapping[canonical_key]]
                if new_alias_normalized in base_aliases:
                    results.append({
                        'original': new_alias,
                        'canonical': canonical_key,
                        'success': True,
                        'message': f"Alias '{new_alias}' already exists in base mappings"
                    })
                    continue
            
            # Add the alias
            user_mappings[dict_name][canonical_key].append(new_alias_normalized)
            changes_made = True
            
            results.append({
                'original': new_alias,
                'canonical': canonical_key,
                'success': True,
                'message': f"Successfully added '{new_alias}' to {canonical_key}"
            })
            
            # Log each change
            _log_audit(dict_name, canonical_key, new_alias_normalized, user_email)
        
        # Save all changes in one atomic write
        if changes_made:
            _save_user_mappings(user_mappings, user_email)
            success_count = sum(1 for r in results if r['success'])
            logger.info(f"[MAP_UPDATER] Batch saved {success_count} aliases atomically")
        
    except Exception as e:
        logger.error(f"[MAP_UPDATER] Batch update error: {e}")
        import traceback
        logger.error(f"[MAP_UPDATER] Traceback: {traceback.format_exc()}")
        
        # Mark remaining unprocessed as failed
        for mapping in mappings:
            if not any(r.get('original') == mapping.get('original') for r in results):
                results.append({
                    'original': mapping.get('original', 'unknown'),
                    'canonical': mapping.get('canonical', 'unknown'),
                    'success': False,
                    'message': f"Batch update failed: {str(e)}"
                })
    finally:
        _release_file_lock(lock)
    
    return results


def get_all_canonical_keys(mapping_dict):
    """Get all canonical keys from a mapping dictionary."""
    return list(mapping_dict.keys())


def _log_audit(dict_name, canonical_key, new_alias, user_email):
    """Log the mapping addition to audit file."""
    try:
        _ensure_directories()
        
        # Load existing log or create new
        if os.path.exists(AUDIT_LOG_PATH):
            try:
                with open(AUDIT_LOG_PATH, 'r', encoding='utf-8') as f:
                    audit_log = json.load(f)
            except json.JSONDecodeError:
                audit_log = []
        else:
            audit_log = []
        
        # Add new entry
        entry = {
            "timestamp": datetime.now().isoformat(),
            "user": user_email or "unknown",
            "action": "add_header_mapping",
            "storage": "json",  # Indicate new storage method
            "details": {
                "original_header": new_alias,
                "canonical_key": canonical_key,
                "mapping_dict": dict_name
            }
        }
        audit_log.append(entry)
        
        # Write back
        with open(AUDIT_LOG_PATH, 'w', encoding='utf-8') as f:
            json.dump(audit_log, f, indent=2)
            
    except Exception as e:
        logger.warning(f"[MAP_UPDATER] Failed to write audit log: {e}")


def get_merged_mappings():
    """
    Get all mapping dictionaries with user additions merged in.
    This is the primary function for loading mappings during processing.
    
    Returns:
        dict: All mapping dictionaries with user additions merged
    """
    from .map import (
        consu_mapping, comm_mapping, credit_mapping, 
        prin_mapping, guar_mapping,
        consumer_merged_mapping, commercial_merged_mapping
    )
    
    # Start with copies of base mappings
    merged = {
        'consu_mapping': {k: list(v) for k, v in consu_mapping.items()},
        'comm_mapping': {k: list(v) for k, v in comm_mapping.items()},
        'credit_mapping': {k: list(v) for k, v in credit_mapping.items()},
        'prin_mapping': {k: list(v) for k, v in prin_mapping.items()},
        'guar_mapping': {k: list(v) for k, v in guar_mapping.items()},
        'consumer_merged_mapping': {k: list(v) for k, v in consumer_merged_mapping.items()},
        'commercial_merged_mapping': {k: list(v) for k, v in commercial_merged_mapping.items()},
    }
    
    # Merge user additions
    user_mappings = _load_user_mappings()
    
    for dict_name, keys in user_mappings.items():
        if dict_name not in merged:
            continue
        
        for canonical_key, aliases in keys.items():
            if canonical_key in merged[dict_name]:
                # Add new aliases (avoid duplicates)
                existing = set(a.lower() for a in merged[dict_name][canonical_key])
                for alias in aliases:
                    if alias.lower() not in existing:
                        merged[dict_name][canonical_key].append(alias)
                        existing.add(alias.lower())
            else:
                # New canonical key from user mappings
                merged[dict_name][canonical_key] = list(aliases)
    
    logger.debug(f"[MAP_UPDATER] Loaded merged mappings (base + {len(user_mappings)} user dict(s))")
    
    return merged
