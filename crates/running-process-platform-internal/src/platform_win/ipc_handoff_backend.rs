//! Backend side of the v1 connection handoff: adopt the pipe handle the broker
//! duplicated into this process and serve the client's connection on it.

use std::io::{self, Read, Write};
use std::os::windows::io::{AsRawHandle as _, FromRawHandle as _, OwnedHandle, RawHandle};

use winapi::shared::winerror::ERROR_IO_PENDING;
use winapi::um::errhandlingapi::GetLastError;
use winapi::um::fileapi::{ReadFile, WriteFile};
use winapi::um::handleapi::CloseHandle;
use winapi::um::ioapiset::GetOverlappedResult;
use winapi::um::minwinbase::OVERLAPPED;
use winapi::um::synchapi::CreateEventW;

/// A handed-off connection that arrived but is not adopted yet. The handle
/// value travels inside the offer frame, so nothing precedes it here.
pub struct LegacyHandoffReceipt(());

/// A client connection adopted from the broker.
pub struct LegacyAdoptedConnection(OwnedHandle);

/// Nothing arrives out of band on this platform.
pub fn legacy_receive_handoff(
    _control: &interprocess::local_socket::Stream,
) -> io::Result<LegacyHandoffReceipt> {
    Ok(LegacyHandoffReceipt(()))
}

impl LegacyHandoffReceipt {
    /// Adopt the handle named by the offer frame. It must be a handle the
    /// broker duplicated into this process and that nothing else owns.
    pub fn adopt(self, offered_value: u64) -> io::Result<LegacyAdoptedConnection> {
        if offered_value == 0 {
            return Err(io::Error::other("offer carries no handle"));
        }
        // SAFETY: the broker transferred ownership of this handle value.
        let handle = unsafe { OwnedHandle::from_raw_handle(offered_value as RawHandle) };
        Ok(LegacyAdoptedConnection(handle))
    }
}

/// One blocking overlapped read or write. The broker's listener creates the
/// pipe overlapped, so plain synchronous I/O is not valid on it.
fn overlapped_transfer(
    handle: RawHandle,
    buffer: *mut u8,
    length: usize,
    write: bool,
) -> io::Result<usize> {
    let length = u32::try_from(length).unwrap_or(u32::MAX);
    // SAFETY: the caller keeps `buffer` valid for `length` bytes, and this
    // function waits for completion before the buffer or OVERLAPPED goes away.
    unsafe {
        let event = CreateEventW(std::ptr::null_mut(), 1, 0, std::ptr::null());
        if event.is_null() {
            return Err(io::Error::last_os_error());
        }
        let mut overlapped: OVERLAPPED = std::mem::zeroed();
        overlapped.hEvent = event;
        let mut transferred = 0_u32;
        let immediate = if write {
            WriteFile(
                handle.cast(),
                buffer.cast_const().cast(),
                length,
                &mut transferred,
                &mut overlapped,
            )
        } else {
            ReadFile(
                handle.cast(),
                buffer.cast(),
                length,
                &mut transferred,
                &mut overlapped,
            )
        };
        let completed = immediate != 0
            || (GetLastError() == ERROR_IO_PENDING
                && GetOverlappedResult(handle.cast(), &mut overlapped, &mut transferred, 1) != 0);
        let result = if completed {
            Ok(transferred as usize)
        } else {
            Err(io::Error::last_os_error())
        };
        CloseHandle(event);
        result
    }
}

impl Read for LegacyAdoptedConnection {
    fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
        overlapped_transfer(
            self.0.as_raw_handle(),
            buffer.as_mut_ptr(),
            buffer.len(),
            false,
        )
    }
}

impl Write for LegacyAdoptedConnection {
    fn write(&mut self, buffer: &[u8]) -> io::Result<usize> {
        overlapped_transfer(
            self.0.as_raw_handle(),
            buffer.as_ptr().cast_mut(),
            buffer.len(),
            true,
        )
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}
