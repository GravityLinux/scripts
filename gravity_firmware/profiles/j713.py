# SPDX-License-Identifier: MIT
from .m4 import J616C_ISP_SETFILE, collect_m4


def collect(raw, source, package, open_firmware, **kwargs):
    collect_m4("j713", "garden", raw, source, package, open_firmware,
               trackpad=True, include_fallbacks=False, camera=J616C_ISP_SETFILE,
               **kwargs)
