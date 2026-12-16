# SPDX-License-Identifier: MIT
from .m5 import J813_ISP_SETFILE, collect_m5


def collect(raw, source, package, open_firmware, **kwargs):
    collect_m5("j813", raw, source, package, open_firmware,
               trackpad=True, camera=J813_ISP_SETFILE, **kwargs)
