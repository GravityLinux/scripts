# SPDX-License-Identifier: MIT
from .m5 import collect_m5


def collect(raw, source, package, open_firmware, **kwargs):
    collect_m5("j873s", raw, source, package, open_firmware, trackpad=False, **kwargs)
