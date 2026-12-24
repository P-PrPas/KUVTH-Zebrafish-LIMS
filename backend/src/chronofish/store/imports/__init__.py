"""Durable import drafts, isolated from the live entity snapshot."""

from .commit import ImportCommits
from .drafts import ImportDrafts
from .followups import ImportFollowUps
from .reads import ImportReads
from .revert import ImportReverts


class ImportRepository(ImportDrafts, ImportReads, ImportCommits, ImportFollowUps, ImportReverts):
    """Everything the import API does with a job, one module per stage of its life."""
