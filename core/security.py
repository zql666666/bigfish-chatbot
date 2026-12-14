"""
安全合规模块：
1) 敏感词过滤
2) 反封号：发送前随机延迟，模拟人类节奏
3) 数据加密（AES，可选；配置 encrypt_key 后启用）
"""
import random
import time
from cryptography.fernet import Fernet
from typing import List


class SecurityGuard:
    def __init__(self, config: dict) -> None:
        sec = config or {}
        self.sensitive_words: List[str] = sec.get("sensitive_words", [])
        self.enable_anti_ban: bool = sec.get("enable_anti_ban", True)
        self.min_delay: float = sec.get("min_delay", 0.5)
        self.max_delay: float = sec.get("max_delay", 2.0)
        key = sec.get("encrypt_key")
        self.cipher = Fernet(key) if key else None

    def filter_content(self, text: str) -> str:
        for w in self.sensitive_words:
            if w:
                text = text.replace(w, "*" * len(w))
        return text

    def anti_ban_delay(self) -> None:
        if self.enable_anti_ban:
            time.sleep(random.uniform(self.min_delay, self.max_delay))

    def encrypt(self, data: str) -> bytes:
        if not self.cipher:
            raise RuntimeError("未配置 encrypt_key，无法加密")
        return self.cipher.encrypt(data.encode())

    def decrypt(self, token: bytes) -> str:
        if not self.cipher:
            raise RuntimeError("未配置 encrypt_key，无法解密")
        return self.cipher.decrypt(token).decode()
