//! Backend side of the v1 connection handoff: receive the descriptor the
//! broker passes over the control connection and serve the adopted stream.

use std::io::{self, Read, Write};
use std::os::fd::{AsFd as _, AsRawFd as _, FromRawFd as _};
use std::os::unix::net::UnixStream;

/// Bytes of the one-time token that ride along with the descriptor.
const TOKEN_BYTES: usize = 16;

/// A handed-off connection that arrived but is not adopted yet.
pub struct LegacyHandoffReceipt(UnixStream);

/// A client connection adopted from the broker.
pub struct LegacyAdoptedConnection(UnixStream);

/// Take the `SCM_RIGHTS` message that precedes the offer frame on `control`.
pub fn legacy_receive_handoff(
    control: &interprocess::local_socket::Stream,
) -> io::Result<LegacyHandoffReceipt> {
    let socket_fd = match control {
        interprocess::local_socket::Stream::UdSocket(socket) => socket.as_fd().as_raw_fd(),
    };
    let mut token = [0_u8; TOKEN_BYTES];
    let mut iov = libc::iovec {
        iov_base: token.as_mut_ptr().cast(),
        iov_len: token.len(),
    };
    // SAFETY: CMSG_SPACE only computes aligned ancillary storage size.
    let control_len = unsafe { libc::CMSG_SPACE(std::mem::size_of::<libc::c_int>() as _) };
    let slots = (control_len as usize).div_ceil(std::mem::size_of::<libc::cmsghdr>());
    let mut ancillary = (0..slots)
        // SAFETY: an all-zero cmsghdr is a valid, empty header.
        .map(|_| unsafe { std::mem::zeroed::<libc::cmsghdr>() })
        .collect::<Vec<_>>();
    // SAFETY: an all-zero msghdr is a valid, empty message.
    let mut message = unsafe { std::mem::zeroed::<libc::msghdr>() };
    message.msg_iov = &mut iov;
    message.msg_iovlen = 1;
    message.msg_control = ancillary.as_mut_ptr().cast();
    message.msg_controllen = control_len as _;

    // SAFETY: every msghdr pointer references live, correctly sized storage.
    let received = unsafe { libc::recvmsg(socket_fd, &mut message, 0) };
    if received < 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: recvmsg initialized the control buffer it was given.
    let header = unsafe { libc::CMSG_FIRSTHDR(&message) };
    if header.is_null() {
        return Err(io::Error::other("missing SCM_RIGHTS control message"));
    }
    // SAFETY: a non-null header points into the initialized control buffer,
    // and an SCM_RIGHTS payload carries a newly owned descriptor.
    let adopted = unsafe {
        if (*header).cmsg_level != libc::SOL_SOCKET || (*header).cmsg_type != libc::SCM_RIGHTS {
            return Err(io::Error::other("unexpected handoff control message"));
        }
        UnixStream::from_raw_fd(*libc::CMSG_DATA(header).cast::<libc::c_int>())
    };
    if received as usize != TOKEN_BYTES {
        return Err(io::Error::other("short SCM_RIGHTS handoff read"));
    }
    Ok(LegacyHandoffReceipt(adopted))
}

impl LegacyHandoffReceipt {
    /// Adopt the connection. The descriptor travelled out of band, so the
    /// offer frame's handle value is not used on this platform.
    pub fn adopt(self, _offered_value: u64) -> io::Result<LegacyAdoptedConnection> {
        Ok(LegacyAdoptedConnection(self.0))
    }
}

impl Read for LegacyAdoptedConnection {
    fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
        self.0.read(buffer)
    }
}

impl Write for LegacyAdoptedConnection {
    fn write(&mut self, buffer: &[u8]) -> io::Result<usize> {
        self.0.write(buffer)
    }

    fn flush(&mut self) -> io::Result<()> {
        self.0.flush()
    }
}
