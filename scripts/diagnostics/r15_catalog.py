"""Verify Windows catalog members and their Microsoft signer using local trust only."""

import ctypes as c
from ctypes import wintypes as w
from msvcrt import get_osfhandle


class Guid(c.Structure):
    _fields_ = [("a", w.DWORD), ("b", w.WORD), ("c", w.WORD), ("d", c.c_ubyte * 8)]


class CatalogInfo(c.Structure):
    _fields_ = [("size", w.DWORD), ("path", w.WCHAR * 260)]


class CatalogMember(c.Structure):
    _fields_ = [
        ("size", w.DWORD), ("version", w.DWORD), ("catalog", w.LPCWSTR), ("tag", w.LPCWSTR), ("path", w.LPCWSTR),
        ("file", w.HANDLE), ("hash", c.c_void_p), ("hash_size", w.DWORD), ("context", c.c_void_p), ("admin", w.HANDLE),
    ]


class TrustData(c.Structure):
    _fields_ = [
        ("size", w.DWORD), ("policy", c.c_void_p), ("client", c.c_void_p), ("ui", w.DWORD), ("revocation", w.DWORD),
        ("choice", w.DWORD), ("member", c.c_void_p), ("action", w.DWORD), ("state", w.HANDLE), ("url", w.LPWSTR),
        ("flags", w.DWORD), ("context", w.DWORD), ("signature", c.c_void_p),
    ]


class ProviderCertificate(c.Structure):
    _fields_ = [("size", w.DWORD), ("certificate", c.c_void_p)]


def api(library, name, result, *arguments):
    func = getattr(library, name)
    func.restype, func.argtypes = result, arguments
    return func


class WindowsCatalog:
    def __init__(self, windows):
        self.catalog_root = windows / "System32/CatRoot"
        trust = c.WinDLL("wintrust", winmode=0x800)
        crypto = c.WinDLL("crypt32", winmode=0x800)
        self.acquire = api(trust, "CryptCATAdminAcquireContext2", w.BOOL, c.POINTER(w.HANDLE), c.POINTER(Guid), w.LPCWSTR, c.c_void_p, w.DWORD)
        self.release = api(trust, "CryptCATAdminReleaseContext", w.BOOL, w.HANDLE, w.DWORD)
        self.hash_file = api(trust, "CryptCATAdminCalcHashFromFileHandle2", w.BOOL, w.HANDLE, w.HANDLE,
                             c.POINTER(w.DWORD), c.c_void_p, w.DWORD)
        self.lookup = api(trust, "CryptCATAdminEnumCatalogFromHash", w.HANDLE, w.HANDLE, c.c_void_p, w.DWORD, w.DWORD, c.POINTER(w.HANDLE))
        self.info = api(trust, "CryptCATCatalogInfoFromContext", w.BOOL, w.HANDLE, c.POINTER(CatalogInfo), w.DWORD)
        self.release_catalog = api(trust, "CryptCATAdminReleaseCatalogContext", w.BOOL, w.HANDLE, w.HANDLE, w.DWORD)
        self.verify = api(trust, "WinVerifyTrust", w.LONG, w.HWND, c.POINTER(Guid), c.POINTER(TrustData))
        self.provider = api(trust, "WTHelperProvDataFromStateData", c.c_void_p, w.HANDLE)
        self.signer = api(trust, "WTHelperGetProvSignerFromChain", c.c_void_p, c.c_void_p, w.DWORD, w.BOOL, w.DWORD)
        self.cert = api(trust, "WTHelperGetProvCertFromChain", c.POINTER(ProviderCertificate), c.c_void_p, w.DWORD)
        self.cert_name = api(crypto, "CertGetNameStringW", w.DWORD, c.c_void_p, w.DWORD, w.DWORD,
                             c.c_void_p, w.LPWSTR, w.DWORD)
        self.action = Guid(0x00AAC56B, 0xCD44, 0x11D0, (c.c_ubyte * 8)(0x8C, 0xC2, 0, 0xC0, 0x4F, 0xC2, 0x95, 0xEE))

    def microsoft_signer(self, state):
        provider = self.provider(state)
        signer = self.signer(provider, 0, False, 0) if provider else None
        cert = self.cert(signer, 0) if signer else None
        if not cert:
            return False
        organization = c.create_unicode_buffer(128)
        oid = c.c_char_p(b"2.5.4.10")
        chars = self.cert_name(cert.contents.certificate, 3, 0, c.cast(oid, c.c_void_p), organization, len(organization))
        return 2 <= chars <= len(organization) and organization.value == "Microsoft Corporation"

    def member(self, path, read_handle, canonical):
        for algorithm in ("SHA256", "SHA1"):
            admin = w.HANDLE()
            if not self.acquire(c.byref(admin), None, algorithm, None, 0):
                continue
            try:
                if self.find(path, read_handle, admin, canonical):
                    return True
            finally:
                self.release(admin, 0)
        return False

    def find(self, path, read_handle, admin, canonical):
        from pathlib import Path

        size = w.DWORD(64)
        digest = (c.c_ubyte * size.value)()
        if not self.hash_file(admin, read_handle, c.byref(size), digest, 0) or size.value not in {20, 32}:
            return False
        catalog = self.lookup(admin, digest, size.value, 0, None)
        if not catalog:
            return False
        try:
            info = CatalogInfo()
            info.size = c.sizeof(info)
            if not self.info(catalog, c.byref(info), 0):
                return False
            catalog_path = Path(info.path)
            if not catalog_path.is_relative_to(self.catalog_root):
                return False
            canonical(catalog_path)
            member = CatalogMember(c.sizeof(CatalogMember), 0, str(catalog_path), bytes(digest[:size.value]).hex().upper(),
                                   str(path), read_handle, c.cast(digest, c.c_void_p), size.value, None, admin)
            data = TrustData(c.sizeof(TrustData), None, None, 2, 0, 2, c.cast(c.pointer(member), c.c_void_p),
                             1, None, None, 0x1010, 0, None)
            try:
                return self.verify(None, c.byref(self.action), c.byref(data)) == 0 and self.microsoft_signer(data.state)
            finally:
                data.action = 2
                self.verify(None, c.byref(self.action), c.byref(data))
        finally:
            self.release_catalog(admin, catalog, 0)

    def verify_file(self, path, stream, canonical):
        return self.member(path, get_osfhandle(stream.fileno()), canonical)
