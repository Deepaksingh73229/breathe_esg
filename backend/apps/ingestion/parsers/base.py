"""
Base parser interface.

All source-specific parsers inherit from BaseParser and implement:
- validate_file(): Check if file is structurally sound
- parse(): Yield RawDataRow objects
- normalize(): Convert raw data to ActivityRecord fields

This abstraction allows us to add new source types (e.g., Oracle, Workday)
without touching the ingestion pipeline logic.
"""
from abc import ABC, abstractmethod
from typing import Generator, Dict, Any, List


class ParseResult:
    """Structured result from parsing a single row."""
    def __init__(self, 
                 status: str,  # valid, invalid, suspicious, skipped
                 raw_payload: Dict[str, Any],
                 errors: List[str] = None,
                 normalized_data: Dict[str, Any] = None):
        self.status = status
        self.raw_payload = raw_payload
        self.errors = errors or []
        self.normalized_data = normalized_data or {}


class BaseParser(ABC):
    """
    Abstract base class for all data source parsers.

    Subclasses must implement:
    - validate_file(file_obj) -> bool
    - parse_rows(file_obj) -> Generator[ParseResult]
    """

    def __init__(self, organization, ingestion_run):
        """
        Args:
            organization: The Organization this data belongs to
            ingestion_run: The IngestionRun being populated
        """
        self.organization = organization
        self.ingestion_run = ingestion_run

    @abstractmethod
    def validate_file(self, file_obj) -> bool:
        """Quick structural validation before full parsing."""
        pass

    @abstractmethod
    def parse_rows(self, file_obj) -> Generator[ParseResult, None, None]:
        """Parse the file and yield one ParseResult per logical row."""
        pass

    def detect_encoding(self, file_obj) -> str:
        """Auto-detect file encoding. SAP exports often use UTF-8 or Latin-1."""
        import chardet
        raw = file_obj.read(4096)
        file_obj.seek(0)
        result = chardet.detect(raw)
        return result.get("encoding", "utf-8") or "utf-8"
