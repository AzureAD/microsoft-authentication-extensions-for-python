"""Implements a Windows Specific TokenCache, and provides auxiliary helper types."""
import ctypes
import errno
import msvcrt
import os
import stat
from contextlib import ExitStack
from ctypes import wintypes

_LOCAL_FREE = ctypes.windll.kernel32.LocalFree
_GET_LAST_ERROR = ctypes.windll.kernel32.GetLastError
_MEMCPY = ctypes.cdll.msvcrt.memcpy
_MEMCPY.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]  # Note:
    # Suggested by https://github.com/AzureAD/microsoft-authentication-extensions-for-python/issues/85  # pylint: disable=line-too-long
    # Matching https://docs.microsoft.com/en-us/cpp/c-runtime-library/reference/memcpy-wmemcpy?view=msvc-160  # pylint: disable=line-too-long
_CRYPT_PROTECT_DATA = ctypes.windll.crypt32.CryptProtectData
_CRYPT_UNPROTECT_DATA = ctypes.windll.crypt32.CryptUnprotectData
_CRYPTPROTECT_UI_FORBIDDEN = 0x01


_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_advapi = ctypes.WinDLL("advapi32", use_last_error=True)
_create_file = _kernel.CreateFileW
_create_file.restype = wintypes.HANDLE
_create_file.argtypes = (
    wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [("length", wintypes.DWORD), ("descriptor", wintypes.LPVOID),
                ("inherit_handle", wintypes.BOOL)]


def _user_sid():
    # GetCurrentThreadEffectiveToken() is the pseudo-handle -6. TokenUser
    # contains SID_AND_ATTRIBUTES followed by at most SECURITY_MAX_SID_SIZE bytes.
    token_user = ctypes.create_string_buffer(2 * ctypes.sizeof(wintypes.LPVOID) + 68)
    size = wintypes.DWORD()
    if not _advapi.GetTokenInformation(
            wintypes.HANDLE(-6), 1, token_user, ctypes.sizeof(token_user), ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    sid = wintypes.LPWSTR()
    if not _advapi.ConvertSidToStringSidW(
            wintypes.LPVOID.from_buffer(token_user), ctypes.byref(sid)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return sid.value
    finally:
        _kernel.LocalFree(sid)


def create_private_file(location):
    """Create a new cache file without ever inheriting directory access rules."""
    sid = _user_sid()
    # Explicit owner, protected DACL: only that user can read, write and delete.
    sddl = f"O:{sid}D:P(A;;FRFWSD;;;{sid})"
    descriptor = wintypes.LPVOID()
    if not _advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        attributes = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), descriptor, False)
        handle = wintypes.HANDLE(_create_file(
            os.fsdecode(location), 0x40000000, 0, ctypes.byref(attributes),
            1, 0, None))  # GENERIC_WRITE, no sharing, CREATE_NEW
        if handle.value == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        _kernel.LocalFree(descriptor)

    with ExitStack() as cleanup:
        cleanup.callback(os.unlink, location)
        cleanup.callback(_kernel.CloseHandle, handle)
        flags = wintypes.DWORD()
        if not _kernel.GetVolumeInformationByHandleW(
                handle, None, 0, None, None, ctypes.byref(flags), None, 0):
            raise ctypes.WinError(ctypes.get_last_error())
        if not flags.value & 0x8:  # FILE_PERSISTENT_ACLS
            raise PermissionError(errno.EACCES, "Cache requires persistent ACLs", location)
        fd = msvcrt.open_osfhandle(handle.value, os.O_WRONLY | os.O_BINARY | os.O_NOINHERIT)
        cleanup.pop_all()  # The descriptor now owns the handle.
        return fd


def touch_file(location):
    """Update a marker by handle without traversing a final reparse point."""
    handle = wintypes.HANDLE(_create_file(
        os.fsdecode(location), 0x180,  # FILE_READ_ATTRIBUTES | FILE_WRITE_ATTRIBUTES
        7, None, 4, 0x00200000, None))  # Share all, OPEN_ALWAYS, FILE_FLAG_OPEN_REPARSE_POINT
    if handle.value == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # FileAttributeTagInfo returns two DWORDs: attributes and reparse tag.
        info = (wintypes.DWORD * 2)()
        if not _kernel.GetFileInformationByHandleEx(handle, 9, info, ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if info[0] & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError(errno.ELOOP, "Refusing to touch a reparse point", location)
        now = wintypes.FILETIME()
        _kernel.GetSystemTimeAsFileTime(ctypes.byref(now))
        if not _kernel.SetFileTime(handle, None, ctypes.byref(now), ctypes.byref(now)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        _kernel.CloseHandle(handle)


class DataBlob(ctypes.Structure):  # pylint: disable=too-few-public-methods
    """A wrapper for interacting with the _CRYPTOAPI_BLOB type and its many aliases. This type is
    exposed from Wincrypt.h in XP and above.

    The memory associated with a DataBlob itself does not need to be freed, as the Python runtime
    will correctly clean it up. However, depending on the data it points at, it may still need to be
    freed. For instance, memory created by ctypes.create_string_buffer is already managed, and needs
    to not be freed. However, memory allocated by CryptProtectData and CryptUnprotectData must have
    LocalFree called on pbData.

    See documentation for this type at:
    https://msdn.microsoft.com/en-us/7a06eae5-96d8-4ece-98cb-cf0710d2ddbd
    """
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def raw(self):
        # type: () -> bytes
        """Copies the message from the DataBlob in natively allocated memory into Python controlled
        memory.
        :return A byte array that matches what is stored in native-memory."""
        cb_data = int(self.cbData)
        pb_data = self.pbData
        blob_buffer = ctypes.create_string_buffer(cb_data)
        _MEMCPY(blob_buffer, pb_data, cb_data)
        return blob_buffer.raw

_err_description = {
    # Keys came from real world observation, values came from winerror.h (http://errors (Microsoft internal))
    -2146893813: "Key not valid for use in specified state.",
    -2146892987: "The requested operation cannot be completed. "
        "The computer must be trusted for delegation and "
        "the current user account must be configured to allow delegation. "
        "See also https://docs.microsoft.com/en-us/windows/security/threat-protection/security-policy-settings/enable-computer-and-user-accounts-to-be-trusted-for-delegation",
    13: "The data is invalid.",
    }

# This code is modeled from a StackOverflow question, which can be found here:
# https://stackoverflow.com/questions/463832/using-dpapi-with-python
class WindowsDataProtectionAgent(object):
    """A mechanism for interacting with the Windows DP API Native library, e.g. Crypt32.dll."""

    def __init__(self, entropy=None):
        # type: (str) -> None
        self._entropy_blob = None
        if entropy:
            entropy_utf8 = entropy.encode('utf-8')
            blob_buffer = ctypes.create_string_buffer(entropy_utf8, len(entropy_utf8))
            self._entropy_blob = DataBlob(len(entropy_utf8), blob_buffer)

    def protect(self, message):
        # type: (str) -> bytes
        """Encrypts a message.
        :return cipher text holding the original message."""

        message = message.encode('utf-8')
        message_buffer = ctypes.create_string_buffer(message, len(message))
        message_blob = DataBlob(len(message), message_buffer)
        result = DataBlob()

        if self._entropy_blob:
            entropy = ctypes.byref(self._entropy_blob)
        else:
            entropy = None

        if _CRYPT_PROTECT_DATA(
                ctypes.byref(message_blob),
                u"python_data",  # pylint: disable=redundant-u-string-prefix
                entropy,
                None,
                None,
                _CRYPTPROTECT_UI_FORBIDDEN,
                ctypes.byref(result)):
            try:
                return result.raw()
            finally:
                _LOCAL_FREE(result.pbData)

        err_code = _GET_LAST_ERROR()
        raise OSError(None, _err_description.get(err_code, ''), None, err_code)

    def unprotect(self, cipher_text):
        # type: (bytes) -> str
        """Decrypts cipher text that is provided.
        :return The original message hidden in the cipher text."""
        ct_buffer = ctypes.create_string_buffer(cipher_text, len(cipher_text))
        ct_blob = DataBlob(len(cipher_text), ct_buffer)
        result = DataBlob()

        if self._entropy_blob:
            entropy = ctypes.byref(self._entropy_blob)
        else:
            entropy = None

        if _CRYPT_UNPROTECT_DATA(
                ctypes.byref(ct_blob),
                None,
                entropy,
                None,
                None,
                _CRYPTPROTECT_UI_FORBIDDEN,
                ctypes.byref(result)
        ):
            try:
                return result.raw().decode('utf-8')
            finally:
                _LOCAL_FREE(result.pbData)
        err_code = _GET_LAST_ERROR()
        raise OSError(None, _err_description.get(err_code, ''), None, err_code)
