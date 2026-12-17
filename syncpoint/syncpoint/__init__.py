"""SyncPoint: a small SaaS source connector that never loses its place."""
from .client import AuthError, RateLimited, SaaSClient, in_process
from .destination import SimulatedCrash, SQLiteDestination
from .fake_saas import FakeHelpdesk, FakeServer
from .objects import HELPDESK_OBJECTS, ReadOptions, SourceObject
from .pipeline import Pipeline

__all__ = ["AuthError", "RateLimited", "SaaSClient", "in_process", "SimulatedCrash",
           "SQLiteDestination", "FakeHelpdesk", "FakeServer", "HELPDESK_OBJECTS",
           "ReadOptions", "SourceObject", "Pipeline"]
