"""
scte35_injector.py
Manages SCTE-35 XML generation and atomic spooling for tsp spliceinject.
"""

from __future__ import annotations

import logging
import os
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree as ET

logger = logging.getLogger(__name__)

DEFAULT_SPOOL_DIR = Path("/spool/scte35")


@dataclass
class SpliceInsertEvent:
    event_id: int
    duration_seconds: float
    out_of_network: bool = True
    immediate: bool = True
    auto_return: bool = True
    pts_adjustment: int = 0
    program_id: int = 1
    created_at: float = field(default_factory=time.time)

    @property
    def duration_pts(self) -> int:
        return int(self.duration_seconds * 90_000) & 0x1_FFFF_FFFF


class SCTE35XMLBuilder:
    @staticmethod
    def build_splice_insert(event: SpliceInsertEvent) -> str:
        root = ET.Element("tsduck")
        sit = ET.SubElement(
            root, "splice_information_table", 
            protocol_version="0", 
            pts_adjustment=str(event.pts_adjustment), 
            tier="0x0FFF"
        )
        
        cmd = ET.SubElement(
            sit, "splice_insert",
            splice_event_id=f"0x{event.event_id:08X}",
            splice_event_cancel="false",
            out_of_network="true" if event.out_of_network else "false",
            splice_immediate="true" if event.immediate else "false",
            unique_program_id=str(event.program_id),
            avail_num="0",
            avails_expected="0"
        )

        if event.out_of_network and event.duration_seconds > 0:
            ET.SubElement(
                cmd, "break_duration",
                auto_return="true" if event.auto_return else "false",
                duration=str(event.duration_pts)
            )

        ET.indent(root, space="  ")
        return ET.tostring(root, encoding="unicode")

    @staticmethod
    def build_return_to_network(event_id: int, program_id: int = 1) -> str:
        root = ET.Element("tsduck")
        sit = ET.SubElement(
            root, "splice_information_table", 
            protocol_version="0", 
            pts_adjustment="0", 
            tier="0x0FFF"
        )
        
        ET.SubElement(
            sit, "splice_insert",
            splice_event_id=f"0x{event_id:08X}",
            splice_event_cancel="false",
            out_of_network="false",
            splice_immediate="true",
            unique_program_id=str(program_id),
            avail_num="0",
            avails_expected="0"
        )

        ET.indent(root, space="  ")
        return ET.tostring(root, encoding="unicode")

    @staticmethod
    def build_splice_null() -> str:
        root = ET.Element("tsduck")
        sit = ET.SubElement(
            root, "splice_information_table", 
            protocol_version="0", 
            pts_adjustment="0", 
            tier="0x0FFF"
        )
        ET.SubElement(sit, "splice_null")
        ET.indent(root, space="  ")
        return ET.tostring(root, encoding="unicode")


class SpoolWriter:
    def __init__(self, spool_dir: Path):
        self.spool_dir = Path(spool_dir)
        self._lock = threading.Lock()
        self.spool_dir.mkdir(parents=True, exist_ok=True)

    def write(self, xml_content: str, name_hint: str = "event") -> Path:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        filename = f"{ts}_{name_hint}.xml"
        final_path = self.spool_dir / filename

        with self._lock:
            fd, tmp_path = tempfile.mkstemp(dir=str(self.spool_dir), suffix=".tmp", prefix=".w_")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(xml_content)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp_path, str(final_path))
                return final_path
            except Exception:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise

    def list_pending(self) -> list[Path]:
        return sorted(self.spool_dir.glob("*.xml"))

    def clear(self):
        for f in self.list_pending():
            try:
                f.unlink()
            except OSError:
                pass


class SCTE35Injector:
    def __init__(self, spool_dir: str | Path = DEFAULT_SPOOL_DIR, start_event_id: int = 0x24AAF0D2, program_id: int = 1):
        self._spool = SpoolWriter(Path(spool_dir))
        self._builder = SCTE35XMLBuilder()
        self._event_id = start_event_id
        self._program_id = program_id
        self._lock = threading.Lock()

        self.total_inserts = 0
        self.total_nulls = 0
        self.total_returns = 0

    def _next_event_id(self) -> int:
        with self._lock:
            eid = self._event_id
            self._event_id = (self._event_id + 1) & 0xFFFFFFFF
            return eid

    def inject_splice_insert(self, duration_seconds: float) -> Path:
        event_id = self._next_event_id()
        event = SpliceInsertEvent(event_id=event_id, duration_seconds=duration_seconds, program_id=self._program_id)
        xml = self._builder.build_splice_insert(event)
        path = self._spool.write(xml, name_hint=f"{event_id:08X}_insert")
        self.total_inserts += 1
        return path

    def inject_return_to_network(self) -> Path:
        event_id = self._next_event_id()
        xml = self._builder.build_return_to_network(event_id, self._program_id)
        path = self._spool.write(xml, name_hint=f"{event_id:08X}_return")
        self.total_returns += 1
        return path

    def heartbeat(self) -> Path:
        xml = self._builder.build_splice_null()
        path = self._spool.write(xml, name_hint="null_heartbeat")
        self.total_nulls += 1
        return path

    def get_stats(self) -> dict:
        return {
            "total_inserts": self.total_inserts,
            "total_returns": self.total_returns,
            "total_nulls": self.total_nulls,
            "pending_files": len(self._spool.list_pending()),
        }

    def clear_spool(self):
        self._spool.clear()