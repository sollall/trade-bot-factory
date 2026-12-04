"""EIP-712 の署名。eth-account が要る (uv sync --group okxlimit)。秘密鍵は環境変数からだけ読む"""

from __future__ import annotations

from typing import Protocol


class Signer(Protocol):
    address: str

    def sign_typed_data(self, sign_data: dict) -> str: ...


class EthAccountSigner:
    def __init__(self, private_key: str) -> None:
        try:
            from eth_account import Account
        except ImportError:
            raise RuntimeError("eth-account が入っていない。uv sync --group okxlimit で入れる") from None
        self._account = Account.from_key(private_key)
        self.address = self._account.address

    def sign_typed_data(self, sign_data: dict) -> str:
        """sign_data は OKX が返す {domain, types, message, primaryType}。そのまま EIP-712 で署名する"""
        from eth_account.messages import encode_typed_data

        signed = self._account.sign_message(encode_typed_data(full_message=sign_data))
        sig = signed.signature.hex()
        return sig if sig.startswith("0x") else "0x" + sig
