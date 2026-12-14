//! Nonbootable, disposable 256 MiB NVMe fixture. No host formatting tools or mounts.
//! MBR + one 255 MiB FAT16 partition; MORPH.ID is the sole seeded file.
const START: u32 = 2048;
const SECTORS: u32 = 255 * 2048;
const FAT_SECTORS: usize = 256;
const ROOT: usize = 512 * (1 + 2 * FAT_SECTORS);
const DATA: usize = ROOT + 512 * 32;
const MARKER: &[u8] = b"MORPH NVME PRIVATE WRITE TEST 01\r\n";

pub(super) fn seed(chunk: &mut [u8], mib: u64) {
    assert_eq!(chunk.len(), 1024 * 1024);
    chunk[510..512].copy_from_slice(&[0x55, 0xaa]);
    if mib == 0 {
        chunk[440..444].copy_from_slice(b"MRPH");
        // Non-active, FAT16 LBA. Geometry is not used for LBA access.
        chunk[446..454].copy_from_slice(&[0, 32, 33, 0, 0x0e, 0xfe, 0xff, 0xff]);
        chunk[454..458].copy_from_slice(&START.to_le_bytes());
        chunk[458..462].copy_from_slice(&SECTORS.to_le_bytes());
        return;
    }
    assert_eq!(mib, 1);
    chunk[..3].copy_from_slice(&[0xeb, 0x3c, 0x90]);
    chunk[3..11].copy_from_slice(b"MORPH   ");
    chunk[11..13].copy_from_slice(&512u16.to_le_bytes());
    chunk[13] = 8; // sectors per cluster
    chunk[14] = 1; // reserved sectors
    chunk[16] = 2; // mirrored FATs
    chunk[17..19].copy_from_slice(&512u16.to_le_bytes());
    chunk[21] = 0xf8;
    chunk[22..24].copy_from_slice(&(FAT_SECTORS as u16).to_le_bytes());
    chunk[24] = 63;
    chunk[26] = 255;
    chunk[28..32].copy_from_slice(&START.to_le_bytes());
    chunk[32..36].copy_from_slice(&SECTORS.to_le_bytes());
    chunk[36] = 0x80;
    chunk[38] = 0x29;
    chunk[39..43].copy_from_slice(b"LAB1");
    chunk[43..54].copy_from_slice(b"MORPH LAB  ");
    chunk[54..62].copy_from_slice(b"FAT16   ");
    for start in [512, 512 * (1 + FAT_SECTORS)] {
        chunk[start..start + 6].copy_from_slice(&[0xf8, 0xff, 0xff, 0xff, 0xff, 0xff]);
    }
    chunk[ROOT..ROOT + 11].copy_from_slice(b"MORPH LAB  ");
    chunk[ROOT + 11] = 8; // volume label
    let entry = &mut chunk[ROOT + 32..ROOT + 64];
    entry[..11].copy_from_slice(b"MORPH   ID ");
    entry[11] = 0x20;
    entry[24..26].copy_from_slice(&0x5821u16.to_le_bytes()); // 2024-01-01
    entry[26] = 2;
    entry[28..32].copy_from_slice(&(MARKER.len() as u32).to_le_bytes());
    chunk[DATA..DATA + MARKER.len()].copy_from_slice(MARKER);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fixture_is_fat16_and_has_no_proof_file() {
        let mut page = vec![0; 1024 * 1024];
        seed(&mut page, 0);
        assert_eq!(page[450], 0x0e);
        assert_eq!(START + SECTORS, 256 * 2048);
        page.fill(0);
        seed(&mut page, 1);
        let clusters = (SECTORS as usize - DATA / 512) / page[13] as usize;
        assert!((4085..65525).contains(&clusters));
        assert!(clusters + 2 <= FAT_SECTORS * 256);
        assert_eq!(&page[512..518], &page[512 * 257..512 * 257 + 6]);
        assert_eq!(&page[DATA..DATA + MARKER.len()], MARKER);
        assert_eq!(page[ROOT + 64], 0);
    }
}
