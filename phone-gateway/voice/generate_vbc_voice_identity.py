#!/usr/bin/env python3
"""Generate code digests/offsets from the fixed privately extracted boot ELF.

No phone access. Requires pyelftools; generated metadata contains no code bytes.
Other firmware requires a new review, not merely replacing an input filename.
"""
import argparse
import hashlib
import itertools
import struct
from pathlib import Path
from elftools.elf.elffile import ELFFile

IMAGE_SHA256 = "3e8d402ea9e618dc16a4e975fb3ed50fdde4e5e6c5308b197bd71e5e03a675b5"
FUNCTIONS = (
    "audio_cmd_copy", "aud_send_msg", "snd_pcm_attach_substream",
    "snd_pcm_release_substream", "agdsp_access_enable", "agdsp_access_disable",
    "mcdt_dac_dma_enable", "mcdt_dac_dma_disable", "mcdt_dac_dma_phy_addr",
    "mcdt_dac_dma_chan_ack_sel", "mcdt_reg_update", "check_agcp_mcdt_clock",
    "audio_mem_alloc", "audio_mem_free", "audio_addr_ap2dsp",
    "sprd_dma_stop", "sprd_dma_terminate_all", "sprd_dma_probe", "vchan_complete",
    "get_scene_data", "startup_get_ref", "trigger_get_ref",
    "scene_voice_startup", "scene_voice_trigger",
    "regmap_lock_spinlock", "regmap_unlock_spinlock", "_regmap_bus_reg_read",
    "regmap_mmio_read", "regmap_mmio_read32le",
)
GLOBALS = {
    "g_aud_ipc": 0x12A8C58,
    "g_agdsp_access": 0x12A8A60,
    "memphys": 0x12A8EE8,
    "mem_dma_phys": 0x12A8EF0,
    "membase": 0x12A8EF8,
    "g_dac_channel": 0x12A8F00,
    "mcdt_mutex": 0x12A9220,
    "mcdt_dac_dma_channel": 0x12A9240,
    "agcp_ahb_gpr": 0x12A9270,  # Four identical names exist: use reviewed offset.
    "mcdt_lock": 0x12A9278,
    "mcdt_reg_size": 0x12A927C,
    "scene_data": 0x12DD060,
}


def function_digests(image, origin, address, size, alternatives):
    """Accept whole-function profiles emitted by this image's alternatives.

    All sites of one CPU feature switch together. No bytes are ignored and no
    patch is performed by the module. This fixed image needs only non-PC-
    relative replacements; other relocation/callback forms require new review.
    """
    if size <= 0 or address < origin or address - origin + size > len(image):
        raise ValueError("function outside the fixed image")
    sites = [row for row in alternatives if row[0] < address + size and row[0] + row[3] > address]
    features = sorted({row[2] for row in sites})
    if len(features) > 4:
        raise ValueError("too many unreviewed CPU feature combinations")
    occupied = set()
    for original, replacement, feature, original_size, replacement_size in sites:
        if feature not in (1, 5) or original_size != replacement_size or not original_size or original_size % 4:
            raise ValueError("unreviewed alternative feature/callback/length")
        if original < address or original + original_size > address + size:
            raise ValueError("alternative crosses function boundary")
        if replacement < origin or replacement - origin + replacement_size > len(image):
            raise ValueError("replacement outside the fixed image")
        offsets = set(range(original, original + original_size))
        if occupied & offsets:
            raise ValueError("overlapping alternatives")
        occupied |= offsets
        for offset in range(0, replacement_size, 4):
            word = int.from_bytes(image[replacement - origin + offset:replacement - origin + offset + 4], "little")
            if (word & 0x7C000000 == 0x14000000 or word & 0xFF000010 == 0x54000000 or
                    word & 0x7E000000 in (0x34000000, 0x36000000) or
                    word & 0x1F000000 == 0x10000000 or word & 0x3B000000 == 0x18000000):
                raise ValueError("PC-relative alternative requires reviewed relocation")
    results = []
    for selected in itertools.product((False, True), repeat=len(features)):
        enabled = {feature for feature, on in zip(features, selected) if on}
        data = bytearray(image[address - origin:address - origin + size])
        for original, replacement, feature, original_size, _ in sites:
            if feature in enabled:
                data[original - address:original - address + original_size] = image[replacement - origin:replacement - origin + original_size]
        digest = hashlib.sha256(data).digest()
        if digest not in results:
            results.append(digest)
    return results


def generate(path):
    if hashlib.sha256(path.read_bytes()).hexdigest() != IMAGE_SHA256:
        raise ValueError("boot ELF is not the reviewed fixed image")
    with path.open("rb") as stream:
        elf = ELFFile(stream)
        symbols = sorted((sym["st_value"], sym.name) for sym in
                         elf.get_section_by_name(".symtab").iter_symbols()
                         if sym.name and sym["st_value"])
        text = next(address for address, name in symbols if name == "_text")
        section = elf.get_section_by_name(".kernel")
        image, origin = section.data(), section["sh_addr"]
    named = {name: address for address, name in symbols}
    alternatives = []
    for offset in range(named["__alt_instructions"], named["__alt_instructions_end"], 12):
        original, replacement, feature, original_size, replacement_size = struct.unpack_from("<iiHBB", image, offset - origin)
        alternatives.append((offset + original, offset + 4 + replacement, feature, original_size, replacement_size))
    rows = []
    for name in FUNCTIONS:
        hits = [i for i, (_, symbol) in enumerate(symbols) if symbol == name]
        if len(hits) != 1:
            raise ValueError(f"function not unique: {name}")
        i = hits[0]
        address = symbols[i][0]
        end = next(value for value, _ in symbols[i + 1:] if value > address)
        if not 0 < end - address <= 8192:
            raise ValueError(f"unreviewed function extent: {name}")
        digests = function_digests(image, origin, address, end - address, alternatives)
        rows.append((name, address - text, end - address, digests))
    for name, offset in GLOBALS.items():
        if (text + offset, name) not in symbols:
            raise ValueError(f"reviewed global offset missing: {name}")
    lines = ["/* Generated fixed-image identity metadata; no executable bytes. */",
             "#ifndef ORIGINAL_SIM_VBC_VOICE_IDENTITY_H",
             "#define ORIGINAL_SIM_VBC_VOICE_IDENTITY_H",
             "struct vbc_code_identity { const char *name; unsigned long offset; unsigned int bytes, variants; const u8 (*digest)[32]; };",
             "enum vbc_symbol_id {"]
    lines += [f"\tVBC_SYM_{name.upper()}," for name, *_ in rows]
    lines += ["\tVBC_SYM_COUNT", "};"]
    for name, _, _, digests in rows:
        lines.append(f"static const u8 vbc_digest_{name}[][32] = {{")
        for digest in digests:
            lines.append("\t{" + ",".join(f"0x{byte:02x}" for byte in digest) + "},")
        lines.append("};")
    lines.append("static const struct vbc_code_identity vbc_code[] = {")
    for name, offset, size, digests in rows:
        lines.append(f'\t{{"{name}", 0x{offset:x}UL, {size}, {len(digests)}, vbc_digest_{name}}},')
    lines += ["};"]
    lines += [f"#define VBC_GLOBAL_{name.upper()} 0x{offset:x}UL" for name, offset in GLOBALS.items()]
    lines += ["#endif", ""]
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("boot_elf", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.write_text(generate(args.boot_elf))
    print(f"Generated {len(FUNCTIONS)} function digests and {len(GLOBALS)} global offsets")
