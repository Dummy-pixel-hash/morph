//! Pin diagnostic artifact bytes before executing an experimental QEMU build.
//! Hashes do not establish publisher identity or a sandbox.
use std::{collections::BTreeMap, ffi::c_void, fs, io::Read, path::Path, ptr};

pub const DEFAULT_MANIFEST: &str =
    "77b22ed8eff81e8a75c598513a0e4702244381a2a131c5dc5bbccf34eb27a789";
pub const DEFAULT_FIRMWARE: &str =
    "79a81861b12e574895a95f1ec00793f36dbdcb47a6015c3bbd03b75c3b9e036e";
type Handle = *mut c_void;

#[link(name = "bcrypt")]
unsafe extern "system" {
    fn BCryptOpenAlgorithmProvider(
        algorithm: *mut Handle,
        id: *const u16,
        implementation: *const u16,
        flags: u32,
    ) -> i32;
    fn BCryptCreateHash(
        algorithm: Handle,
        hash: *mut Handle,
        object: *mut u8,
        object_size: u32,
        secret: *mut u8,
        secret_size: u32,
        flags: u32,
    ) -> i32;
    fn BCryptHashData(hash: Handle, input: *mut u8, size: u32, flags: u32) -> i32;
    fn BCryptFinishHash(hash: Handle, output: *mut u8, size: u32, flags: u32) -> i32;
    fn BCryptDestroyHash(hash: Handle) -> i32;
    fn BCryptCloseAlgorithmProvider(algorithm: Handle, flags: u32) -> i32;
}

struct Algorithm(Handle);
impl Drop for Algorithm {
    fn drop(&mut self) {
        unsafe {
            BCryptCloseAlgorithmProvider(self.0, 0);
        }
    }
}
struct Hash(Handle);
impl Drop for Hash {
    fn drop(&mut self) {
        unsafe {
            BCryptDestroyHash(self.0);
        }
    }
}
fn status(code: i32) -> Result<(), String> {
    if code < 0 {
        Err(format!("SHA256 CNG error 0x{:08x}", code as u32))
    } else {
        Ok(())
    }
}

fn sha256(mut source: impl Read) -> Result<String, String> {
    let id: Vec<u16> = "SHA256".encode_utf16().chain(Some(0)).collect();
    let mut algorithm = ptr::null_mut();
    unsafe {
        status(BCryptOpenAlgorithmProvider(
            &mut algorithm,
            id.as_ptr(),
            ptr::null(),
            0,
        ))?;
    }
    let algorithm = Algorithm(algorithm);
    let mut hash = ptr::null_mut();
    unsafe {
        status(BCryptCreateHash(
            algorithm.0,
            &mut hash,
            ptr::null_mut(),
            0,
            ptr::null_mut(),
            0,
            0,
        ))?;
    }
    let hash = Hash(hash);
    let mut data = vec![0u8; 128 * 1024];
    loop {
        let n = source.read(&mut data).map_err(|e| e.to_string())?;
        if n == 0 {
            break;
        }
        unsafe {
            status(BCryptHashData(hash.0, data.as_mut_ptr(), n as u32, 0))?;
        }
    }
    let mut output = [0u8; 32];
    unsafe {
        status(BCryptFinishHash(
            hash.0,
            output.as_mut_ptr(),
            output.len() as u32,
            0,
        ))?;
    }
    Ok(output.iter().map(|b| format!("{b:02x}")).collect())
}

pub fn valid_digest(s: &str) -> bool {
    s.len() == 64 && s.bytes().all(|b| b.is_ascii_hexdigit())
}

fn verify_bytes(source: impl Read, expected: &str, label: &str) -> Result<(), String> {
    if !valid_digest(expected) {
        return Err(format!("Invalid expected SHA256 for {label}"));
    }
    let actual = sha256(source)?;
    if !actual.eq_ignore_ascii_case(expected) {
        return Err(format!("SHA256 mismatch for {label}: {actual}"));
    }
    Ok(())
}

pub fn verify_file(path: &Path, expected: &str) -> Result<(), String> {
    crate::storage::check_existing(path)?;
    verify_bytes(
        fs::File::open(path).map_err(|e| e.to_string())?,
        expected,
        &path.display().to_string(),
    )
}

/// Compatibility check only, after the independent package hash check. GDI-only
/// builds also advertise x-morph-d3d11, but cannot submit a D3D frame.
pub fn verify_graphics(qemu: &Path, d3d11: bool, stats: bool) -> Result<(), String> {
    let mut file = fs::File::open(qemu).map_err(|e| e.to_string())?;
    let mut required: Vec<&[u8]> = Vec::new();
    if d3d11 {
        required.push(b"MORPH: D3D11 first frame submitted");
    }
    if stats {
        required.push(b"x-morph-stats\0");
    }
    let mut buffer = vec![0u8; 128 * 1024];
    let mut carry = 0;
    while !required.is_empty() {
        let n = file.read(&mut buffer[carry..]).map_err(|e| e.to_string())?;
        if n == 0 {
            return Err("Pinned QEMU lacks requested graphics capabilities".into());
        }
        let end = carry + n;
        required.retain(|marker| !buffer[..end].windows(marker.len()).any(|w| w == *marker));
        carry = end.min(64);
        buffer.copy_within(end - carry..end, 0);
    }
    Ok(())
}

fn parse_manifest(contents: &str) -> Result<BTreeMap<String, String>, String> {
    let mut entries = BTreeMap::new();
    for line in contents.lines() {
        let (hash, name) = line
            .split_once(" *")
            .or_else(|| line.split_once("  "))
            .ok_or("Invalid SHA256SUMS entry")?;
        let name = name.to_ascii_lowercase();
        if !valid_digest(hash)
            || name.is_empty()
            || name.len() > 100
            || !name
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.'))
            || !(name.ends_with(".exe") || name.ends_with(".dll"))
            || name.starts_with('.')
            || entries.insert(name, hash.to_owned()).is_some()
        {
            return Err("Unsafe, invalid or duplicate SHA256SUMS entry".into());
        }
    }
    if !entries.contains_key("qemu-system-aarch64.exe") {
        return Err("SHA256SUMS must include qemu-system-aarch64.exe".into());
    }
    Ok(entries)
}

pub fn verify(
    qemu: &Path,
    firmware: &Path,
    manifest_digest: &str,
    firmware_digest: &str,
) -> Result<(), String> {
    if !qemu
        .file_name()
        .and_then(|n| n.to_str())
        .is_some_and(|n| n.eq_ignore_ascii_case("qemu-system-aarch64.exe"))
    {
        return Err("Experimental QEMU must be named qemu-system-aarch64.exe".into());
    }
    let directory = qemu.parent().ok_or("QEMU path has no parent")?;
    let manifest = directory.join("SHA256SUMS");
    crate::storage::check_existing(&manifest)?;
    if fs::metadata(&manifest).map_err(|e| e.to_string())?.len() > 128 * 1024 {
        return Err("SHA256SUMS is too large".into());
    }
    let contents = fs::read(&manifest).map_err(|e| e.to_string())?;
    verify_bytes(contents.as_slice(), manifest_digest, "QEMU SHA256SUMS")?;
    let entries = parse_manifest(std::str::from_utf8(&contents).map_err(|e| e.to_string())?)?;
    for (name, digest) in &entries {
        verify_file(&directory.join(name), digest)?;
    }
    for item in fs::read_dir(directory).map_err(|e| e.to_string())? {
        let item = item.map_err(|e| e.to_string())?;
        let name = item.file_name().to_string_lossy().to_ascii_lowercase();
        if (name.ends_with(".dll") || name.ends_with(".exe")) && !entries.contains_key(&name) {
            return Err(format!(
                "Unlisted executable in diagnostic QEMU directory: {name}"
            ));
        }
    }
    verify_file(firmware, firmware_digest)?;
    eprintln!(
        "Experimental QEMU package manifest, binaries and firmware match expected SHA256 pins"
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn cng_known_vectors() {
        assert_eq!(
            sha256(&b"abc"[..]).unwrap(),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
        assert_eq!(
            sha256(&b""[..]).unwrap(),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
        assert!(verify_bytes(&b"abc"[..], DEFAULT_FIRMWARE, "fixture").is_err());
    }
    #[test]
    fn manifest_rejects_path_traversal_and_duplicates() {
        let hash = "0".repeat(64);
        let exe = format!("{hash} *qemu-system-aarch64.exe");
        assert!(parse_manifest(&exe).is_ok());
        for name in [
            "../a.dll",
            "C:a.dll",
            "a.dll:stream",
            "a/b.dll",
            "QEMU-SYSTEM-AARCH64.EXE",
            "data.txt",
        ] {
            assert!(parse_manifest(&format!("{exe}\n{hash} *{name}")).is_err());
        }
    }
}
