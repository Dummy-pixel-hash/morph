use std::ffi::c_void;

#[repr(C)]
struct MemoryStatus {
    length: u32,
    load: u32,
    total_phys: u64,
    avail_phys: u64,
    total_page: u64,
    avail_page: u64,
    total_virtual: u64,
    avail_virtual: u64,
    avail_extended: u64,
}

#[link(name = "kernel32")]
unsafe extern "system" {
    fn GlobalMemoryStatusEx(status: *mut c_void) -> i32;
}

pub const HOST_RESERVE_MIB: u64 = 1024;

#[derive(Debug, PartialEq, Eq)]
pub struct BootResources {
    pub cpus: u32,
    pub memory_mib: u64,
}

impl BootResources {
    pub fn validate(&self, host_cpus: u32, available_mib: u64) -> Result<(), String> {
        if !(1..=4).contains(&self.cpus) || self.cpus > host_cpus {
            return Err(format!(
                "vCPU allocation must be between 1 and {}",
                host_cpus.min(4)
            ));
        }
        if !(1024..=8192).contains(&self.memory_mib) || self.memory_mib % 256 != 0 {
            return Err("RAM allocation must be 1024–8192 MiB in 256 MiB increments".into());
        }
        let required = self.memory_mib + HOST_RESERVE_MIB;
        if available_mib < required {
            return Err(format!(
                "Insufficient host RAM: {available_mib} MiB available, {required} MiB required including host reserve"
            ));
        }
        Ok(())
    }

    pub fn admit(&self) -> Result<(), String> {
        let cpus = std::thread::available_parallelism()
            .map_err(|e| e.to_string())?
            .get() as u32;
        let memory = available_memory_mib()?;
        self.validate(cpus, memory)
    }
}

pub fn available_memory_mib() -> Result<u64, String> {
    let mut status = MemoryStatus {
        length: std::mem::size_of::<MemoryStatus>() as u32,
        load: 0,
        total_phys: 0,
        avail_phys: 0,
        total_page: 0,
        avail_page: 0,
        total_virtual: 0,
        avail_virtual: 0,
        avail_extended: 0,
    };
    if unsafe { GlobalMemoryStatusEx((&mut status as *mut MemoryStatus).cast()) } == 0 {
        return Err(std::io::Error::last_os_error().to_string());
    }
    Ok(status.avail_phys / (1024 * 1024))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn resource_policy_enforces_bounds_and_reserve() {
        let valid = BootResources {
            cpus: 2,
            memory_mib: 2048,
        };
        assert!(valid.validate(8, 3072).is_ok());
        assert!(valid.validate(8, 3071).is_err());
        assert!(valid.validate(1, 4096).is_err());
        for cpus in [0, 5, u32::MAX] {
            assert!(
                BootResources {
                    cpus,
                    memory_mib: 2048
                }
                .validate(8, 16384)
                .is_err()
            );
        }
        for memory_mib in [0, 1023, 1025, 8193, u64::MAX] {
            assert!(
                BootResources {
                    cpus: 1,
                    memory_mib
                }
                .validate(8, u64::MAX)
                .is_err()
            );
        }
    }
}
