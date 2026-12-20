SHELL := /bin/bash
.PHONY: all iso rootfs run-qemu smoke verify clean help

all: iso

iso:
	bash scripts/build_iso.sh

rootfs:
	bash scripts/build_rootfs.sh

run-qemu: iso
	bash scripts/run_qemu.sh

smoke:
	bash scripts/vm_smoke.sh

verify:
	bash scripts/verify.sh

clean:
	rm -rf build dist

help:
	@echo "make iso       Build dist/chef-os.iso (UEFI + BIOS hybrid; CHEF_BAKE_MODEL=0 for lite ISO)"
	@echo "make rootfs    Build/cache the Alpine rootfs used by the ISO"
	@echo "make run-qemu  Build ISO and boot it in QEMU"
	@echo "make smoke     Boot headless QEMU and run the quick desktop input smoke check"
	@echo "make verify    Boot headless QEMU and run end-to-end agent/GUI checks"
	@echo "make clean     Remove build/ and dist/"
