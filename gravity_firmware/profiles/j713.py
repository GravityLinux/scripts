# SPDX-License-Identifier: MIT
from .m4 import collect_m4


def collect(raw, source, package, open_firmware):
    collect_m4("j713", "garden", raw, source, package, open_firmware,
               trackpad=True, include_fallbacks=False)
