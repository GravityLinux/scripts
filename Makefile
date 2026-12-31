PREFIX=/usr/local
SYS_PREFIX=$(PREFIX)
CONFIG_DIR=/etc/default
BIN_DIR=$(PREFIX)/bin
SCRIPTS=gravity-diagnose gravity-fwupdate update-graviton
ARCH_SCRIPTS=update-grub first-boot
UNITS=first-boot.service
MULTI_USER_WANTS=first-boot.service
DRACUT_CONF_DIR=$(PREFIX)/lib/dracut/dracut.conf.d
DRACUT_MODULES_DIR=$(PREFIX)/lib/dracut/modules.d
SYSTEMD_UNIT_DIR=$(PREFIX)/lib/systemd/system
UDEV_RULES_DIR=$(PREFIX)/lib/udev/rules.d
UDEV_HWDB_DIR=$(PREFIX)/lib/udev/hwdb.d
BUILD_SCRIPTS=$(addprefix build/,$(SCRIPTS))
BUILD_ARCH_SCRIPTS=$(addprefix build/,$(ARCH_SCRIPTS))
PYTHON ?= python3
INSTALL_FIRMWARE ?= 1
FIRMWARE_BIN_DIR ?= $(PREFIX)/bin
PYTHON_SITE_PACKAGES ?= $(shell $(PYTHON) -c 'import sysconfig; print(sysconfig.get_path("purelib", vars={"base": "$(PREFIX)", "platbase": "$(PREFIX)"}))')
FIRMWARE_MODULES=$(wildcard gravity_firmware/*.py gravity_firmware/profiles/*.py)

all: $(BUILD_SCRIPTS) $(BUILD_ARCH_SCRIPTS)

build/%: %
	@[ ! -e build ] && mkdir -p build || true
	sed -e s,/etc/default,$(CONFIG_DIR),g "$<" > "$@"
	chmod +x "$@"

clean:
	rm -rf build

check:
	sh tests/test-fwupdate.sh
	$(PYTHON) -m unittest discover -s tests -v

ifeq ($(INSTALL_FIRMWARE),1)
install: install-firmware
uninstall: uninstall-firmware
endif

# RPM builds use the Python wheel instead and set INSTALL_FIRMWARE=0 below.
install-firmware:
	install -d "$(DESTDIR)$(FIRMWARE_BIN_DIR)"
	install -m0755 gravity-fwextract "$(DESTDIR)$(FIRMWARE_BIN_DIR)/gravity-fwextract"
	install -m0755 gravity-beatdrop-extract "$(DESTDIR)$(FIRMWARE_BIN_DIR)/gravity-beatdrop-extract"
	@for module in $(FIRMWARE_MODULES); do \
		install -d "$(DESTDIR)$(PYTHON_SITE_PACKAGES)/$$(dirname "$$module")"; \
		install -m0644 "$$module" "$(DESTDIR)$(PYTHON_SITE_PACKAGES)/$$module" || exit; \
	done

uninstall-firmware:
	rm -f "$(DESTDIR)$(FIRMWARE_BIN_DIR)/gravity-fwextract"
	rm -f "$(DESTDIR)$(FIRMWARE_BIN_DIR)/gravity-beatdrop-extract"
	rm -rf "$(DESTDIR)$(PYTHON_SITE_PACKAGES)/gravity_firmware"

install: all
	install -d $(DESTDIR)$(BIN_DIR)/
	install -m0755 -t $(DESTDIR)$(BIN_DIR)/ $(BUILD_SCRIPTS)
	ln -sf update-graviton $(DESTDIR)$(BIN_DIR)/update-m1n1
	install -dD $(DESTDIR)/etc
	install -dD $(DESTDIR)$(PREFIX)/share/gravity-scripts
	install -m0644 -t $(DESTDIR)$(PREFIX)/share/gravity-scripts functions.sh
	install -dD $(DESTDIR)/$(SYS_PREFIX)/lib/firmware/vendor

install-mkinitcpio: install
	install -dD $(DESTDIR)$(PREFIX)/lib/initcpio/install
	install -m0644 -t $(DESTDIR)$(PREFIX)/lib/initcpio/install initcpio/install/gravity
	install -dD $(DESTDIR)$(PREFIX)/lib/initcpio/hooks
	install -m0644 -t $(DESTDIR)$(PREFIX)/lib/initcpio/hooks initcpio/hooks/gravity

install-dracut: install
	install -dD $(DESTDIR)$(DRACUT_CONF_DIR)
	install -m0644 -t $(DESTDIR)$(DRACUT_CONF_DIR) dracut/dracut.conf.d/10-gravity.conf
	install -dD $(DESTDIR)$(DRACUT_MODULES_DIR)/91kernel-modules-gravity
	install -m0755 -t $(DESTDIR)$(DRACUT_MODULES_DIR)/91kernel-modules-gravity dracut/modules.d/91kernel-modules-gravity/module-setup.sh
	install -dD $(DESTDIR)$(DRACUT_MODULES_DIR)/99gravity-firmware
	install -m0755 -t $(DESTDIR)$(DRACUT_MODULES_DIR)/99gravity-firmware dracut/modules.d/99gravity-firmware/install-gravity-firmware.sh
	install -m0755 -t $(DESTDIR)$(DRACUT_MODULES_DIR)/99gravity-firmware dracut/modules.d/99gravity-firmware/load-gravity-firmware.sh
	install -m0755 -t $(DESTDIR)$(DRACUT_MODULES_DIR)/99gravity-firmware dracut/modules.d/99gravity-firmware/module-setup.sh
	install -m0644 -t $(DESTDIR)$(DRACUT_CONF_DIR) dracut/dracut.conf.d/99-gravity-luks.conf
	install -dD $(DESTDIR)$(DRACUT_MODULES_DIR)/99gravity-encrypt
	install -m0755 -t $(DESTDIR)$(DRACUT_MODULES_DIR)/99gravity-encrypt dracut/modules.d/99gravity-encrypt/module-setup.sh
	install -m0755 -t $(DESTDIR)$(DRACUT_MODULES_DIR)/99gravity-encrypt dracut/modules.d/99gravity-encrypt/gravity-encrypt-premount.sh
	install -dD $(DESTDIR)$(PREFIX)/libexec
	install -m0755 gravity-encrypt-finish $(DESTDIR)$(PREFIX)/libexec/gravity-encrypt-finish
	install -dD $(DESTDIR)$(SYSTEMD_UNIT_DIR)
	install -m0644 -t $(DESTDIR)$(SYSTEMD_UNIT_DIR) systemd/gravity-encrypt-finish.service

install-macsmc-battery: install
	install -dD $(DESTDIR)$(SYSTEMD_UNIT_DIR)
	install -dD $(DESTDIR)$(UDEV_RULES_DIR)
	install -m0755 -t $(DESTDIR)$(SYSTEMD_UNIT_DIR) macsmc-battery/systemd/macsmc-battery-charge-control-end-threshold.path
	install -m0755 -t $(DESTDIR)$(SYSTEMD_UNIT_DIR) macsmc-battery/systemd/macsmc-battery-charge-control-end-threshold.service
	install -m0644 -t $(DESTDIR)$(UDEV_RULES_DIR) macsmc-battery/udev/93-macsmc-battery-charge-control.rules

install-udev-hwdb: install
	install -dD $(DESTDIR)$(UDEV_HWDB_DIR)
	install -m0644 -t $(DESTDIR)$(UDEV_HWDB_DIR) udev/hwdb.d/65-autosuspend-override-gravity-sdhci.hwdb

install-arch: install install-mkinitcpio install-macsmc-battery install-udev-hwdb
	install -m0755 -t $(DESTDIR)$(BIN_DIR)/ $(BUILD_ARCH_SCRIPTS)
	install -dD $(DESTDIR)$(PREFIX)/lib/systemd/system
	install -dD $(DESTDIR)$(PREFIX)/lib/systemd/system/multi-user.target.wants
	install -dD $(DESTDIR)$(PREFIX)/lib/systemd/system/sysinit.target.wants
	install -m0644 -t $(DESTDIR)$(PREFIX)/lib/systemd/system $(addprefix systemd/,$(UNITS))
	ln -sf $(addprefix $(PREFIX)/lib/systemd/system/,$(MULTI_USER_WANTS)) \
		$(DESTDIR)$(PREFIX)/lib/systemd/system/multi-user.target.wants/
	install -dD $(DESTDIR)$(PREFIX)/share/libalpm/hooks
	install -m0644 -t $(DESTDIR)$(PREFIX)/share/libalpm/hooks libalpm/hooks/95-graviton-install.hook

install-fedora: install install-dracut install-macsmc-battery install-udev-hwdb

uninstall:
	rm -f $(addprefix $(DESTDIR)$(BIN_DIR)/,$(SCRIPTS)) $(DESTDIR)$(BIN_DIR)/update-m1n1
	rm -rf $(DESTDIR)$(PREFIX)/share/gravity-scripts

uninstall-mkinitcpio:
	rm -f $(DESTDIR)$(PREFIX)/lib/initcpio/install/gravity
	rm -f $(DESTDIR)$(PREFIX)/lib/initcpio/hooks/gravity

uninstall-dracut:
	rm -f $(DESTDIR)$(DRACUT_CONF_DIR)/10-gravity.conf
	rm -f $(DESTDIR)$(DRACUT_CONF_DIR)/99-gravity-luks.conf
	rm -rf $(DESTDIR)$(DRACUT_MODULES_DIR)/99gravity-encrypt
	rm -f $(DESTDIR)$(PREFIX)/libexec/gravity-encrypt-finish
	rm -f $(DESTDIR)$(SYSTEMD_UNIT_DIR)/gravity-encrypt-finish.service

uninstall-macsmc-battery:
	rm -f $(DESTDIR)$(SYSTEMD_UNIT_DIR)/macsmc-battery-charge-control-end-threshold.path
	rm -f $(DESTDIR)$(SYSTEMD_UNIT_DIR)/macsmc-battery-charge-control-end-threshold.service
	rm -f $(DESTDIR)$(UDEV_RULES_DIR)/93-macsmc-battery-charge-control.rules

uninstall-udev-hwdb:
	rm -f $(DESTDIR)$(UDEV_HWDB_DIR)/65-autosuspend-override-gravity-sdhci.hwdb

uninstall-arch: uninstall-mkinitcpio uninstall-macsmc-battery uninstall-udev-hwdb
	rm -f $(addprefix $(DESTDIR)$(BIN_DIR)/,$(ARCH_SCRIPTS))
	rm -f $(addprefix $(DESTDIR)$(PREFIX)/lib/systemd/system/,$(UNITS))
	rm -f $(addprefix $(DESTDIR)$(PREFIX)/lib/systemd/system/multi-user.target.wants/,$(MULTI_USER_WANTS))
	rm -f $(DESTDIR)$(PREFIX)/share/libalpm/hooks/95-graviton-install.hook

uninstall-fedora: uninstall-dracut uninstall-macsmc-battery uninstall-udev-hwdb

.PHONY: clean \
        check \
        install-firmware \
        uninstall-firmware \
        install \
        install-mkinitcpio \
        install-dracut \
        install-macsmc-battery \
        install-udev-hwdb \
        install-arch \
        install-fedora \
        uninstall \
        uninstall-mkinitcpio \
        uninstall-dracut \
        uninstall-macsmc-battery \
        uninstall-udev-hwdb \
        uninstall-arch \
        uninstall-fedora
