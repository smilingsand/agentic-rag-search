"""Administrative persistence alongside retained legacy ingestion modules.

Lazy exports keep legacy manifest imports independent of the new Asset Store.
"""

__all__ = ['DocumentPersistence', 'RegisteredDocument', 'PersistenceResult',
           'PersistenceInputError', 'PersistenceIntegrityError']


def __getattr__(name):
    if name in __all__:
        from . import persistence
        return getattr(persistence, name)
    raise AttributeError(name)
