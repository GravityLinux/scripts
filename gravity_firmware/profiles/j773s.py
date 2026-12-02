# SPDX-License-Identifier: MIT
from .m4 import collect_m4


def collect(raw, source, package, open_firmware):
    collect_m4("j773s", "sakhalin", raw, source, package, open_firmware,
               trackpad=False, collect_factory_calibration=True)
