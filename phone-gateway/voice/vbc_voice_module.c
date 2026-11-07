// SPDX-License-Identifier: GPL-2.0
/* Fixed TYH211U one-shot diagnostic module. Default is metadata verification
 * only. PCM registration and subsequent audio IO need separate authorization.
 * It does not dial, answer calls, record audio, or replace the system HAL.
 */
#include <linux/module.h>
#include <linux/capability.h>
#include <linux/ctype.h>
#include <linux/device.h>
#include <linux/err.h>
#include <linux/io.h>
#include <linux/jiffies.h>
#include <linux/kallsyms.h>
#include <linux/of.h>
#include <linux/of_address.h>
#include <linux/platform_device.h>
#include <linux/regmap.h>
#include <linux/slab.h>
#include <linux/uaccess.h>
#include <crypto/algapi.h>
#include <crypto/hash.h>
#ifndef VBC_REGMAP_PRIVATE_HEADER
#error "Build requires reviewed fixed BSP drivers/base/regmap/internal.h"
#endif
#include VBC_REGMAP_PRIVATE_HEADER
#include "vbc_voice_dma.h"
#include "vbc_voice_lease.h"
#include "vbc_voice_state.h"
#include "voice_session_limits.h"
#include "vbc_voice_identity.h"

/* Exact GPL-exported declarations in fixed crypto/internal.h. Direct lookup
 * of a registered algorithm avoids the allocator's larval/module autoload path.
 */
extern struct crypto_alg *crypto_alg_lookup(const char *name, u32 type, u32 mask);
extern void *crypto_create_tfm(struct crypto_alg *alg, const struct crypto_type *frontend);

#ifdef VBC_VOICE_VERIFY_ONLY
#define register_pcm false
static const unsigned int duration_s = 60;
static char probe_id[33];
#define VBC_RUN_ID probe_id
module_param_string(probe_id, probe_id, sizeof(probe_id), 0400);
MODULE_PARM_DESC(probe_id, "Read-only attempt nonce used to identify safe cleanup ownership");
#else
static bool register_pcm, hal_verified;
static unsigned int duration_s = VOICE_PROFILE_ENDPOINT_SECONDS;
static char attempt_id[33];
#define VBC_RUN_ID attempt_id
module_param(register_pcm, bool, 0400);
module_param(hal_verified, bool, 0400);
module_param(duration_s, uint, 0400);
module_param_string(attempt_id, attempt_id, sizeof(attempt_id), 0400);
MODULE_PARM_DESC(register_pcm, "Explicitly register one bounded root-only playback endpoint");
MODULE_PARM_DESC(hal_verified, "Runner verified original loaded HAL/tinyalsa identities and non-append opens");
MODULE_PARM_DESC(duration_s, "Absolute endpoint lifetime; bounded by the selected build profile");
MODULE_PARM_DESC(attempt_id, "Required 32-hex single-use runner attempt identifier for PCM mode");
#endif

struct vbc_module_context {
	unsigned long text, symbols[VBC_SYM_COUNT], ipc;
	struct vbc_voice_state_binding state;
	struct vbc_voice_wire wire;
	struct vbc_voice_lease *lease;
	struct vbc_voice_pcm_backend backend;
	struct vbc_voice_pcm *endpoint;
	struct device *parent;
	bool pending_enable, mix_reference;
};
static struct vbc_module_context context;

static bool vbc_kernel_pointer(unsigned long address)
{
	return address >= 0xffffff8000000000UL && address < ~0UL - 0x10000 && !(address & 3);
}

static int vbc_read(unsigned long address, void *out, size_t bytes)
{
	if (!out || !vbc_kernel_pointer(address) || !bytes || bytes > 8192 || address > ~0UL - bytes)
		return -EINVAL;
	return probe_kernel_read(out, (const void *)address, bytes);
}

static int vbc_hash_known_image(void)
{
	struct crypto_alg *algorithm;
	struct crypto_shash *hash;
	struct shash_desc *desc;
	u8 buffer[256], digest[32];
	unsigned long address;
	unsigned int i, variant, offset, bytes;
	bool matched;
	int ret = -ENOENT;

	BUILD_BUG_ON(ARRAY_SIZE(vbc_code) != VBC_SYM_COUNT);
	context.text = kallsyms_lookup_name("_text");
	if (!vbc_kernel_pointer(context.text) || (context.text & 0xfff))
		return -ENODEV;
	algorithm = crypto_alg_lookup("sha256-generic", CRYPTO_ALG_TYPE_SHASH | CRYPTO_ALG_TESTED,
		CRYPTO_ALG_TYPE_MASK | CRYPTO_ALG_TESTED | CRYPTO_ALG_LARVAL |
		CRYPTO_ALG_DEAD | CRYPTO_ALG_DYING | CRYPTO_ALG_INTERNAL);
	if (IS_ERR_OR_NULL(algorithm))
		return algorithm ? PTR_ERR(algorithm) : -ENOENT;
	if (!algorithm->cra_type || algorithm->cra_type->type != CRYPTO_ALG_TYPE_SHASH ||
	    algorithm->cra_init || algorithm->cra_exit || algorithm->cra_module) {
		crypto_mod_put(algorithm);
		return -EOPNOTSUPP;
	}
	hash = crypto_create_tfm(algorithm, algorithm->cra_type);
	if (IS_ERR(hash)) {
		crypto_mod_put(algorithm);
		return PTR_ERR(hash);
	}
	ret = -EOPNOTSUPP;
	if (crypto_shash_digestsize(hash) != sizeof(digest) || crypto_shash_descsize(hash) > 512)
		goto free_hash;
	desc = kzalloc(sizeof(*desc) + crypto_shash_descsize(hash), GFP_KERNEL);
	if (!desc) {
		ret = -ENOMEM;
		goto free_hash;
	}
	desc->tfm = hash;
	for (i = 0; i < VBC_SYM_COUNT; i++) {
		address = kallsyms_lookup_name(vbc_code[i].name);
		ret = -ESTALE;
		if (!address || address - context.text != vbc_code[i].offset ||
		    !vbc_code[i].bytes || vbc_code[i].bytes > 8192 ||
		    !vbc_code[i].variants || vbc_code[i].variants > 16)
			goto free_desc;
		ret = crypto_shash_init(desc);
		if (ret)
			goto free_desc;
		for (offset = 0; offset < vbc_code[i].bytes; offset += bytes) {
			bytes = min_t(unsigned int, sizeof(buffer), vbc_code[i].bytes - offset);
			ret = vbc_read(address + offset, buffer, bytes);
			if (!ret)
				ret = crypto_shash_update(desc, buffer, bytes);
			if (ret)
				goto free_desc;
		}
		ret = crypto_shash_final(desc, digest);
		if (ret)
			goto free_desc;
		ret = -ESTALE;
		matched = false;
		for (variant = 0; variant < vbc_code[i].variants; variant++)
			if (!memcmp(digest, vbc_code[i].digest[variant], sizeof(digest)))
				matched = true;
		if (!matched) {
			goto free_desc;
		}
		context.symbols[i] = address;
	}
	ret = 0;
free_desc:
	if (ret)
		pr_warn("original_sim_voice: run_id=%s code_index=%u code_error=%d\n", VBC_RUN_ID, i, ret);
	kfree(desc);
free_hash:
	crypto_free_shash(hash);
	return ret;
}

/* Private regmap/MMIO layouts are source-CRC checked in the build. Require
 * the original spinlock + uncached little-endian MMIO path, with no clock
 * enable callback or arbitrary readable-register callback under our locks.
 */
struct vbc_mmio_context {
	void __iomem *registers;
	unsigned int value_bytes;
	struct clk *clock;
	void (*write)(struct vbc_mmio_context *, unsigned int, unsigned int);
	unsigned int (*read)(struct vbc_mmio_context *, unsigned int);
};

static int vbc_atomic_regmap(struct regmap *map)
{
	struct regmap metadata;
	struct regmap_bus bus;
	struct vbc_mmio_context mmio;
	int ret;

	BUILD_BUG_ON(offsetof(struct vbc_mmio_context, clock) != 0x10);
	BUILD_BUG_ON(offsetof(struct vbc_mmio_context, read) != 0x20);
	BUILD_BUG_ON(sizeof(struct vbc_mmio_context) != 0x28);

	ret = vbc_read((unsigned long)map, &metadata, sizeof(metadata));
	if (ret)
		return ret;
	if ((unsigned long)metadata.lock != context.symbols[VBC_SYM_REGMAP_LOCK_SPINLOCK] ||
	    (unsigned long)metadata.unlock != context.symbols[VBC_SYM_REGMAP_UNLOCK_SPINLOCK] ||
	    metadata.lock_arg != map || metadata.cache_type != REGCACHE_NONE || metadata.cache_only ||
	    metadata.readable_reg || metadata.volatile_reg || metadata.precious_reg ||
	    metadata.reg_stride != 4 || metadata.format.val_bytes != 4 ||
	    (unsigned long)metadata.reg_read != context.symbols[VBC_SYM__REGMAP_BUS_REG_READ])
		return -ESTALE;
	ret = vbc_read((unsigned long)metadata.bus, &bus, sizeof(bus));
	if (ret)
		return ret;
	if (!bus.fast_io || (unsigned long)bus.reg_read != context.symbols[VBC_SYM_REGMAP_MMIO_READ])
		return -ESTALE;
	ret = vbc_read((unsigned long)metadata.bus_context, &mmio, sizeof(mmio));
	if (ret)
		return ret;
	if (!vbc_kernel_pointer((unsigned long)mmio.registers) || mmio.value_bytes != 4 ||
	    !IS_ERR(mmio.clock) || PTR_ERR(mmio.clock) != -ENODEV ||
	    (unsigned long)mmio.read != context.symbols[VBC_SYM_REGMAP_MMIO_READ32LE])
		return -ESTALE;
	return 0;
}

static int vbc_load_metadata(void)
{
	unsigned long access, access_map, shared, base, clock, physical, dma_physical;
	u32 size, ready, automatic, access_reg, access_mask;
	int ret;

	context.ipc = context.text + VBC_GLOBAL_G_AUD_IPC;
	ret = vbc_read(context.ipc, &context.wire.expected, sizeof(context.wire.expected));
	if (ret)
		return ret;
	if (!vbc_kernel_pointer(context.wire.expected.virtual_address) ||
	    !context.wire.expected.physical_address || context.wire.expected.physical_address > U32_MAX ||
	    context.wire.expected.bytes != 1024)
		return -ESTALE;
	ret = vbc_read(context.text + VBC_GLOBAL_G_AGDSP_ACCESS, &access, sizeof(access));
	if (!ret && (!vbc_kernel_pointer(access) || (access & 7)))
		ret = -ESTALE;
	if (!ret)
		ret = vbc_read(access, &shared, sizeof(shared));
	if (!ret)
		ret = vbc_read(access + 0x20, &ready, sizeof(ready));
	if (!ret)
		ret = vbc_read(access + 0x28, &access_map, sizeof(access_map));
	if (!ret)
		ret = vbc_read(access + 0x38, &automatic, sizeof(automatic));
	if (!ret)
		ret = vbc_read(access + 0x5c, &access_reg, sizeof(access_reg));
	if (!ret)
		ret = vbc_read(access + 0x60, &access_mask, sizeof(access_mask));
	if (!ret)
		ret = vbc_read(context.text + VBC_GLOBAL_MEMBASE, &base, sizeof(base));
	if (!ret)
		ret = vbc_read(context.text + VBC_GLOBAL_AGCP_AHB_GPR, &clock, sizeof(clock));
	if (!ret)
		ret = vbc_read(context.text + VBC_GLOBAL_MEMPHYS, &physical, sizeof(physical));
	if (!ret)
		ret = vbc_read(context.text + VBC_GLOBAL_MEM_DMA_PHYS, &dma_physical, sizeof(dma_physical));
	if (!ret)
		ret = vbc_read(context.text + VBC_GLOBAL_MCDT_REG_SIZE, &size, sizeof(size));
	if (ret)
		return ret;
	if (!vbc_kernel_pointer(shared) || !ready || automatic || !access_mask || (access_reg & 3) ||
	    (access_map & 7) || (clock & 7) || !vbc_kernel_pointer(base) || (base & 0xfff) ||
	    physical != 0x33490000UL || dma_physical != 0x1490000UL || size != 0x170)
		return -ESTALE;
	ret = vbc_atomic_regmap((struct regmap *)access_map);
	if (!ret)
		ret = vbc_atomic_regmap((struct regmap *)clock);
	if (ret)
		return ret;
	context.state.agdsp = (void *)access;
	context.state.dac1_status = (void *)(context.text + VBC_GLOBAL_G_DAC_CHANNEL + 16);
	context.state.dac1_slot = (int *)(context.text + VBC_GLOBAL_MCDT_DAC_DMA_CHANNEL + 4);
	context.state.mcdt_mutex = (struct mutex *)(context.text + VBC_GLOBAL_MCDT_MUTEX);
	context.state.mcdt_lock = (spinlock_t *)(context.text + VBC_GLOBAL_MCDT_LOCK);
	context.state.mcdt_base = (void __iomem *)base;
	context.state.mcdt_clock = (struct regmap *)clock;
	context.wire.ipc_lock = (struct mutex *)(context.ipc + 0xd8);
	return 0;
}

static int vbc_parent_device(void)
{
	struct of_phandle_args spec;
	struct resource resource;
	u32 channels;
	int index, ret;

	context.parent = bus_find_device_by_name(&platform_bus_type, NULL, "sprd-pcm-audio");
	if (!context.parent)
		return -ENODEV;
	if (!context.parent->driver || strcmp(context.parent->driver->name, "sprd-pcm-audio") ||
	    !of_device_is_compatible(context.parent->of_node, "sprd,roc1-pcm-platform"))
		return -ESTALE;
	index = of_property_match_string(context.parent->of_node, "dma-names", "voip_p");
	if (index != 15)
		return -ESTALE;
	ret = of_parse_phandle_with_args(context.parent->of_node, "dmas", "#dma-cells", index, &spec);
	if (ret)
		return ret;
	ret = -ESTALE;
	if (spec.args_count != 1 || spec.args[0] != 16 ||
	    !of_device_is_compatible(spec.np, "sprd,roc1-dma"))
		goto put_node;
	ret = of_property_read_u32(spec.np, "#dma-channels", &channels);
	if (!ret)
		ret = of_address_to_resource(spec.np, 0, &resource);
	if (!ret && (channels != 32 || resource.start != 0x33580000 || resource_size(&resource) != 0x4000))
		ret = -ESTALE;
put_node:
	of_node_put(spec.np);
	return ret;
}

#ifndef VBC_VOICE_VERIFY_ONLY
static int vbc_header(struct vbc_voice_ipc_header *out)
{
	return vbc_read(context.ipc, out, sizeof(*out));
}

static int vbc_voice_active(void)
{
	/* ID5 and these offsets are established by the checked native getters.
	 * A stable snapshot is not serialization against a modem hangup.
	 */
	int first[2], second[2], ret;
	unsigned long scene = context.text + VBC_GLOBAL_SCENE_DATA;

	ret = vbc_read(scene + 0x480 + 5 * 8, &first[0], sizeof(int));
	if (!ret)
		ret = vbc_read(scene + 0xab0 + 5 * 8, &first[1], sizeof(int));
	if (!ret)
		ret = vbc_read(scene + 0x480 + 5 * 8, &second[0], sizeof(int));
	if (!ret)
		ret = vbc_read(scene + 0xab0 + 5 * 8, &second[1], sizeof(int));
	if (ret)
		return ret;
	if (memcmp(first, second, sizeof(first)) || first[0] < 0 || first[1] < 0)
		return -EAGAIN;
	return first[0] > 0 && first[1] > 0;
}

static int vbc_copy(void *parameter, size_t bytes)
{
	int (*copy)(void *, size_t) = (void *)context.symbols[VBC_SYM_AUDIO_CMD_COPY];
	__le16 payload[2];
	int ret;

	if (!parameter || bytes != sizeof(payload))
		return -EINVAL;
	memcpy(payload, parameter, sizeof(payload));
	if (le16_to_cpu(payload[0]) > 1 || le16_to_cpu(payload[1]) != 1)
		return -EINVAL;
	ret = copy(parameter, bytes);
	if (!ret)
		context.pending_enable = !!le16_to_cpu(payload[0]);
	return ret;
}

static int vbc_submit(u16 channel, u32 command, u32 p0, u32 p1, u32 p2, s32 p3)
{
	int (*submit)(u16, u32, u32, u32, u32, s32) = (void *)context.symbols[VBC_SYM_AUD_SEND_MSG];
	int ret;

	if (channel || command != 9 || p0 != 39 || p1 != U32_MAX ||
	    p2 != context.wire.expected.physical_address || p3)
		return -EINVAL;
	/* Protected by the original IPC mutex. An attempted enable remains
	 * pinned until a locally accepted disable; neither result is a DSP ACK.
	 */
	if (context.pending_enable && !context.mix_reference) {
		if (!try_module_get(THIS_MODULE))
			return -ENODEV;
		context.mix_reference = true;
	}
	ret = submit(channel, command, p0, p1, p2, p3);
	if (!ret && !context.pending_enable && context.mix_reference) {
		context.mix_reference = false;
		module_put(THIS_MODULE);
	}
	return ret;
}

static int vbc_claim(void *lease, unsigned int *uid, unsigned long *fifo, bool *owned)
{
	if (!owned)
		return -EINVAL;
	*owned = false;
	/* snd_card_register publishes the node before module_init returns.
	 * Never allow an acquisition that could quarantine an initializing module.
	 */
	if (READ_ONCE(THIS_MODULE->state) != MODULE_STATE_LIVE || !capable(CAP_SYS_RAWIO))
		return -EPERM;
	return vbc_voice_lease_claim(lease, uid, fifo, owned);
}

static int vbc_register_endpoint(void)
{
	struct vbc_voice_lease_binding lease = {
		.pcm_minor = 11, .normal_hal_nonappend_verified = true,
		.state_context = &context.state,
		.attach = (void *)context.symbols[VBC_SYM_SND_PCM_ATTACH_SUBSTREAM],
		.mcdt_enable = (void *)context.symbols[VBC_SYM_MCDT_DAC_DMA_ENABLE],
		.mcdt_disable = (void *)context.symbols[VBC_SYM_MCDT_DAC_DMA_DISABLE],
		.mcdt_fifo = (void *)context.symbols[VBC_SYM_MCDT_DAC_DMA_PHY_ADDR],
		.read_mcdt = vbc_voice_state_read_mcdt,
		.verify_access_state = vbc_voice_state_verify_access,
	};
	struct vbc_voice_dma_binding dma = {
		.device = context.parent, .owner = THIS_MODULE,
		.expected_uid = 6, .expected_fifo = 0x1490004,
		.claim = vbc_claim, .release = vbc_voice_lease_release,
		.native_sync = {
			.stop = (void *)context.symbols[VBC_SYM_SPRD_DMA_STOP],
			.terminate = (void *)context.symbols[VBC_SYM_SPRD_DMA_TERMINATE_ALL],
			.tasklet_function = (void *)context.symbols[VBC_SYM_VCHAN_COMPLETE],
		},
		.alloc = (void *)context.symbols[VBC_SYM_AUDIO_MEM_ALLOC],
		.free = (void *)context.symbols[VBC_SYM_AUDIO_MEM_FREE],
		.translate = (void *)context.symbols[VBC_SYM_AUDIO_ADDR_AP2DSP],
	};
	int ret;

	context.wire.read_header = vbc_header;
	context.wire.voice_active = vbc_voice_active;
	context.wire.copy_parameter = vbc_copy;
	context.wire.submit = vbc_submit;
	ret = vbc_voice_lease_create(&lease, &context.lease);
	if (ret)
		return ret;
	dma.context = context.lease;
	ret = vbc_voice_dma_create(&dma, &context.backend);
	if (ret)
		goto destroy_lease;
	ret = vbc_voice_pcm_register(context.parent, THIS_MODULE, &context.wire, &context.backend,
				     jiffies + duration_s * HZ, &context.endpoint);
	if (!ret)
		return 0;
	vbc_voice_dma_destroy(&context.backend);
destroy_lease:
	vbc_voice_lease_destroy(context.lease);
	context.lease = NULL;
	return ret;
}
#endif /* No callable voice callbacks or endpoint registration in probe build. */

static int __init vbc_module_init(void)
{
	int ret;
	const char *stage = "code_identity";
	unsigned int i;

	if (!duration_s || duration_s > VOICE_PROFILE_ENDPOINT_SECONDS)
		return -EINVAL;
#ifdef VBC_VOICE_VERIFY_ONLY
	if (strlen(probe_id) != 32)
		return -EINVAL;
	for (i = 0; i < 32; i++)
		if (!isxdigit(probe_id[i]))
			return -EINVAL;
#else
	if (register_pcm) {
		if (!hal_verified || strlen(attempt_id) != 32)
			return -EINVAL;
		for (i = 0; i < 32; i++)
			if (!isxdigit(attempt_id[i]))
				return -EINVAL;
	}
#endif
	ret = vbc_hash_known_image();
	if (!ret) {
		stage = "metadata";
		ret = vbc_load_metadata();
	}
	if (!ret) {
		stage = "device";
		ret = vbc_parent_device();
	}
#ifndef VBC_VOICE_VERIFY_ONLY
	if (!ret && register_pcm) {
		stage = "pcm_registration";
		ret = vbc_register_endpoint();
	}
#endif
	if (ret) {
		if (context.parent)
			put_device(context.parent);
		context.parent = NULL;
		pr_err("original_sim_voice: run_id=%s initialization_refused=%d stage=%s pcm_registered=0\n", VBC_RUN_ID, ret, stage);
		return ret;
	}
#ifdef VBC_VOICE_VERIFY_ONLY
	pr_info("original_sim_voice: run_id=%s identity=matched metadata=verified pcm_registered=0 dsp_commands=0 audio_io=0\n", probe_id);
#else
	pr_info("original_sim_voice: run_id=%s identity=matched metadata=verified pcm_registered=%u dsp_commands=0 audio_io=0\n", attempt_id, register_pcm ? 1 : 0);
#endif
	return 0;
}

static void __exit vbc_module_exit(void)
{
	int ret = 0;
#ifndef VBC_VOICE_VERIFY_ONLY
	int error;

	/* Open PCM files, quarantined DMA/lease, or an uncertain mix disable hold
	 * module references and prohibit normal unload. Forced unload is forbidden.
	 */
	if (context.endpoint) {
		ret = vbc_voice_pcm_unregister(context.endpoint);
		error = vbc_voice_dma_destroy(&context.backend);
		if (!ret)
			ret = error;
		error = vbc_voice_lease_destroy(context.lease);
		if (!ret)
			ret = error;
	}
#endif
	if (context.parent)
		put_device(context.parent);
#ifdef VBC_VOICE_VERIFY_ONLY
	pr_info("original_sim_voice: run_id=%s unloaded local_cleanup_error=%d\n", probe_id, ret);
#else
	pr_info("original_sim_voice: run_id=%s unloaded local_cleanup_error=%d\n", attempt_id, ret);
#endif
}
module_init(vbc_module_init);
module_exit(vbc_module_exit);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("Fixed TYH211U bounded original-SIM voice PCM diagnostic");
MODULE_VERSION("1");
