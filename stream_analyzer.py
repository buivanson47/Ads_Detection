"""
stream_analyzer.py
Utility for automated discovery of multicast stream parameters via TSDuck.
"""

from __future__ import annotations

import json
import logging
import re
import socket
import subprocess
from dataclasses import dataclass, field

logger = logging.getLogger("StreamAnalyzer")

PREFERRED_SCTE35_PIDS = [3000, 3001, 3002, 2000, 2001]
RESERVED_PIDS = {
    0x0000, 0x0001, 0x0002, 0x0011, 0x0012, 0x0014, 0x1FFF
}


@dataclass
class StreamInfo:
    service_id: int = 0
    video_pid: int = 0
    audio_pid: int = 0
    pcr_pid: int = 0
    pmt_pid: int = 0
    scte35_pid: int = 3000
    
    bitrate: int = 0
    service_name: str = ""
    video_codec: str = ""
    video_resolution: str = ""
    audio_codec: str = ""
    
    used_pids: list[int] = field(default_factory=list)
    local_ip: str = ""
    interface: str = ""
    
    @property
    def video_pid_hex(self) -> str:
        return f"0x{self.video_pid:04X}"
    
    @property
    def scte35_pid_hex(self) -> str:
        return f"0x{self.scte35_pid:04X}"
    
    def is_valid(self) -> bool:
        return self.service_id > 0 and self.video_pid > 0
    
    def to_dict(self) -> dict:
        data = self.__dict__.copy()
        data["video_pid_hex"] = self.video_pid_hex
        data["scte35_pid_hex"] = self.scte35_pid_hex
        return data


class StreamAnalyzer:
    def __init__(self, input_ip: str, input_port: int, local_ip: str = "", interface: str = "", analyze_duration: int = 8):
        self.input_ip = input_ip
        self.input_port = input_port
        self.local_ip = local_ip
        self.interface = interface
        self.analyze_duration = analyze_duration
    
    def analyze(self) -> StreamInfo:
        info = StreamInfo()
        
        if not self.local_ip or not self.interface:
            self._detect_network_config()
            
        info.local_ip = self.local_ip
        info.interface = self.interface
        
        raw_output = self._execute_ts_analyze()
        if not raw_output:
            return info
        
        self._parse_transport_data(raw_output, info)
        self._parse_service_data(raw_output, info)
        self._parse_pid_data(raw_output, info)
        
        info.scte35_pid = self._resolve_scte35_pid(info.used_pids)
        return info
    
    def _detect_network_config(self):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.connect((self.input_ip, self.input_port))
            detected_ip = sock.getsockname()[0]
            sock.close()
            
            if not self.local_ip:
                self.local_ip = detected_ip
            if not self.interface:
                self.interface = self._resolve_interface(self.local_ip)
        except Exception:
            if not self.local_ip:
                self.local_ip = "0.0.0.0"
            if not self.interface:
                self.interface = "eth0"
    
    def _resolve_interface(self, ip: str) -> str:
        try:
            result = subprocess.run(["ip", "-o", "addr", "show"], capture_output=True, text=True, timeout=5)
            for line in result.stdout.splitlines():
                if ip in line:
                    parts = line.split()
                    if len(parts) >= 2:
                        return parts[1].rstrip(":")
        except Exception:
            pass
        return "eth0"
    
    def _execute_ts_analyze(self) -> str:
        input_addr = f"{self.input_ip}:{self.input_port}"
        cmd = ["tsp"]
        
        if self.local_ip and self.local_ip != "0.0.0.0":
            cmd.extend(["-I", "ip", input_addr, "--local-address", self.local_ip, "--receive-timeout", str(self.analyze_duration * 1000)])
        else:
            cmd.extend(["-I", "ip", input_addr, "--receive-timeout", str(self.analyze_duration * 1000)])
        
        cmd.extend(["-P", "until", "--seconds", str(self.analyze_duration), "-P", "analyze", "-O", "drop"])
        
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=self.analyze_duration + 15)
            return result.stderr + "\n" + result.stdout
        except Exception:
            return ""
    
    def _parse_transport_data(self, output: str, info: StreamInfo):
        for pattern in [r"Selected reference bitrate:\s*\.+\s*([\d,]+)\s*b/s", r"Estimated based on PCR's:\s*\.+\s*([\d,]+)\s*b/s"]:
            match = re.search(pattern, output)
            if match:
                info.bitrate = int(match.group(1).replace(",", ""))
                break
    
    def _parse_service_data(self, output: str, info: StreamInfo):
        match = re.search(r"Service:\s*(0x[0-9A-Fa-f]+)\s*\((\d+)\).*?TS:\s*(0x[0-9A-Fa-f]+)\s*\((\d+)\)", output)
        if match:
            info.service_id = int(match.group(2))
        
        match = re.search(r"Service name:\s*(.+?)(?:\n|,\s*provider)", output)
        if match:
            info.service_name = match.group(1).strip()
        
        match = re.search(r"PMT PID:\s*(0x[0-9A-Fa-f]+)\s*\((\d+)\)", output)
        if match:
            info.pmt_pid = int(match.group(2))
        
        match = re.search(r"PCR PID:\s*(0x[0-9A-Fa-f]+)\s*\((\d+)\)", output)
        if match:
            info.pcr_pid = int(match.group(2))
    
    def _parse_pid_data(self, output: str, info: StreamInfo):
        used_pids = set()
        
        for match in re.finditer(r"PID:\s*(0x[0-9A-Fa-f]+)\s*\((\d+)\)", output):
            used_pids.add(int(match.group(2)))
        
        for match in re.finditer(r"(0x[0-9A-Fa-f]+)\s+(AVC video|HEVC video|MPEG-2 video|MPEG-2 AAC|AAC|AC-3|Digital television service|PMT|Total|Subt\.|Stuffing|PAT|SDT/BAT)\b", output):
            pid_hex = match.group(1)
            pid_type = match.group(2)
            pid_val = int(pid_hex, 16)
            used_pids.add(pid_val)
            
            if "video" in pid_type.lower():
                info.video_pid = pid_val
                info.video_codec = pid_type
                line_match = re.search(rf"{re.escape(pid_hex)}\s+{re.escape(pid_type)}\s*\(([^)]+)\)", output)
                if line_match:
                    res_match = re.search(r"(\d+x\d+)", line_match.group(1))
                    if res_match:
                        info.video_resolution = res_match.group(1)
            
            elif pid_type in ("MPEG-2 AAC", "AAC", "AC-3") and info.audio_pid == 0:
                info.audio_pid = pid_val
                info.audio_codec = pid_type
        
        if info.video_pid == 0:
            match = re.search(r"PID:\s*(0x[0-9A-Fa-f]+)\s*\((\d+)\)\s+(?:.*?)?(AVC|HEVC|MPEG-2)\s*video", output)
            if match:
                info.video_pid = int(match.group(2))
                info.video_codec = f"{match.group(3)} video"
        
        info.used_pids = sorted(used_pids)
    
    def _resolve_scte35_pid(self, used_pids: list[int]) -> int:
        used_set = set(used_pids) | RESERVED_PIDS
        
        for pid in PREFERRED_SCTE35_PIDS:
            if pid not in used_set:
                return pid
        
        for pid in range(2000, 4000):
            if pid not in used_set:
                return pid
        
        return 3000


if __name__ == "__main__":
    import argparse
    
    parser = argparse.ArgumentParser(description="Analyze multicast stream parameters")
    parser.add_argument("--input-ip", required=True)
    parser.add_argument("--input-port", required=True, type=int)
    parser.add_argument("--local-ip", default="")
    parser.add_argument("--interface", default="")
    parser.add_argument("--duration", default=8, type=int)
    parser.add_argument("--json", action="store_true")
    
    args = parser.parse_args()
    analyzer = StreamAnalyzer(args.input_ip, args.input_port, args.local_ip, args.interface, args.duration)
    result = analyzer.analyze()
    
    if args.json:
        print(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))