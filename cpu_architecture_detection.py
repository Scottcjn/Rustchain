import platform
import os

def get_cpu_architecture():
    """Detects the system architecture and returns a standardized string."""
    arch = platform.machine().lower()
    
    # Mapping for exotic hardware detection
    arch_map = {
        'sparc': 'SPARC',
        'mips': 'MIPS',
        'parisc': 'PA-RISC',
        'alpha': 'Alpha',
        'ia64': 'Itanium',
        'm68k': '68K',
        'riscv64': 'RISC-V',
        'riscv32': 'RISC-V',
        's390x': 's390x',
        'ppc': 'PowerPC',
        'ppc64': 'PowerPC',
        'aarch64': 'ARM',
        'armv7l': 'ARM',
        'x86_64': 'x86_64'
    }
    
    return arch_map.get(arch, 'Other')

def get_antiquity_bonus(arch):
    """Returns the bonus RTC amount based on hardware architecture."""
    bonuses = {
        'SPARC': 25,
        'MIPS': 25,
        'PA-RISC': 30,
        'Alpha': 30,
        'Itanium': 20,
        '68K': 30,
        'RISC-V': 25,
        's390x': 30,
        'ARM': 10
    }
    return bonuses.get(arch, 0)

if __name__ == '__main__':
    arch = get_cpu_architecture()
    print(f"Detected Architecture: {arch}")
    print(f"Bonus RTC: {get_antiquity_bonus(arch)}")