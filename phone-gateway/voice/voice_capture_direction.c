// SPDX-License-Identifier: GPL-2.0
/* Fixed TYH211U experiment: extend only an owned scene13 capture startup.
 * Default load is read-only. No PCM/DMA implementation or original firmware
 * file is replaced. Firmware acceptance and digital speech remain unverified.
 */
#include <linux/module.h>
#include <linux/capability.h>
#include <linux/ctype.h>
#include <linux/kallsyms.h>
#include <linux/mutex.h>
#include <linux/rcupdate.h>
#include <linux/sched.h>
#include <linux/slab.h>
#include <linux/uaccess.h>
#include <linux/workqueue.h>
#include <crypto/algapi.h>
#include <crypto/hash.h>
#include "voice_capture_identity.h"

extern struct crypto_alg *crypto_alg_lookup(const char *, u32, u32);
extern void *crypto_create_tfm(struct crypto_alg *, const struct crypto_type *);

static bool activate, hook_active, held;
static bool tail_written, tail_restored = true;
static unsigned int record_type = 1, initial_tail;
struct capture_ipc_header { unsigned long address, physical; u32 bytes; } __packed;
static struct capture_ipc_header ipc_header;
static struct mutex *ipc_lock;
static char attempt_id[33];
static int capture_status = -ENODATA, captured_bytes;
static atomic_t consumed = ATOMIC_INIT(0), callbacks = ATOMIC_INIT(0);
static unsigned long text, addresses[ARRAY_SIZE(capture_codes)];
static u32 replacement;
static DEFINE_MUTEX(control_lock);
module_param(activate, bool, 0400);
module_param_string(attempt_id, attempt_id, sizeof(attempt_id), 0400);
module_param(hook_active, bool, 0400);
module_param(capture_status, int, 0400);
module_param(captured_bytes, int, 0400);
module_param(record_type, uint, 0400);
module_param(initial_tail, uint, 0400);
module_param(tail_restored, bool, 0400);

static int inspect_tail(void)
{
	unsigned long ipc = kallsyms_lookup_name("g_aud_ipc");
	struct capture_ipc_header current_header;
	int ret;
	if (ipc != text + 0x12a8c58UL) return -ESTALE;
	ret = probe_kernel_read(&ipc_header, (void *)ipc, sizeof(ipc_header));
	if (ret || ipc_header.address < 0xffffff8000000000UL || (ipc_header.address & 3) ||
	    !ipc_header.physical || ipc_header.physical > 0xffffffffUL || ipc_header.bytes != 1024) return -ESTALE;
	ipc_lock = (void *)(ipc + 0xd8);
	mutex_lock(ipc_lock);
	ret = probe_kernel_read(&current_header, (void *)ipc, sizeof(current_header));
	if (!ret && memcmp(&current_header, &ipc_header, sizeof(ipc_header))) ret = -ESTALE;
	if (!ret) ret = probe_kernel_read(&initial_tail, (void *)(ipc_header.address + 616), 4);
	mutex_unlock(ipc_lock);
	return ret;
}

/* The IPC message carries only an address, not the copied parameter length.
 * Consequently a later 616-byte startup may reuse our trailing selector.
 * Restore precisely the saved four bytes under the original IPC lock. */
static int restore_tail(void)
{
	struct capture_ipc_header current_header;
	u32 value;
	int ret;
	if (!tail_written || tail_restored) return 0;
	mutex_lock(ipc_lock);
	ret = probe_kernel_read(&current_header, (void *)(text + 0x12a8c58UL), sizeof(current_header));
	if (ret || memcmp(&current_header, &ipc_header, sizeof(ipc_header))) { ret = -ESTALE; goto unlock; }
	ret = probe_kernel_read(&value, (void *)(ipc_header.address + 616), 4);
	if (ret) goto unlock;
	if (value != record_type && value != initial_tail) { ret = -ESTALE; goto unlock; }
	if (value != initial_tail) {
		ret = probe_kernel_write((void *)(ipc_header.address + 616), &initial_tail, 4);
		if (ret) goto unlock;
		wmb();
	}
	ret = probe_kernel_read(&value, (void *)(ipc_header.address + 616), 4);
	if (!ret && value != initial_tail) ret = -EIO;
	if (!ret) tail_restored = true;
unlock:
	mutex_unlock(ipc_lock);
	return ret;
}

static int identity(void)
{
	struct crypto_alg *algorithm;
	struct crypto_shash *hash;
	struct shash_desc *desc;
	u8 block[256], digest[32];
	unsigned i, offset, n;
	int ret = -ESTALE;

	text = kallsyms_lookup_name("_text");
	if (text != 0xffffff8008080000UL)
		return -ENODEV;
	algorithm = crypto_alg_lookup("sha256-generic", CRYPTO_ALG_TYPE_SHASH | CRYPTO_ALG_TESTED,
		CRYPTO_ALG_TYPE_MASK | CRYPTO_ALG_TESTED | CRYPTO_ALG_LARVAL |
		CRYPTO_ALG_DEAD | CRYPTO_ALG_DYING | CRYPTO_ALG_INTERNAL);
	if (IS_ERR_OR_NULL(algorithm))
		return -ENOENT;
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
	if (crypto_shash_digestsize(hash) != 32 || crypto_shash_descsize(hash) > 512) {
		ret = -EOPNOTSUPP; goto free_hash;
	}
	desc = kzalloc(sizeof(*desc) + crypto_shash_descsize(hash), GFP_KERNEL);
	if (!desc) { ret = -ENOMEM; goto free_hash; }
	desc->tfm = hash;
	for (i = 0; i < ARRAY_SIZE(capture_codes); i++) {
		const struct capture_identity *id = &capture_codes[i];
		addresses[i] = kallsyms_lookup_name(id->name);
		if (addresses[i] != text + id->offset || !id->bytes || id->bytes > 8192) {
			ret = -ESTALE; goto free_desc;
		}
		ret = crypto_shash_init(desc);
		for (offset = 0; !ret && offset < id->bytes; offset += n) {
			n = min_t(unsigned, sizeof(block), id->bytes - offset);
			ret = probe_kernel_read(block, (void *)(addresses[i] + offset), n);
			if (!ret) ret = crypto_shash_update(desc, block, n);
		}
		if (!ret) ret = crypto_shash_final(desc, digest);
		if (ret || memcmp(digest, id->digest, sizeof(digest))) {
			pr_warn("voice_capture_direction: identity index=%u rejected\n", i);
			ret = -ESTALE; goto free_desc;
		}
	}
	ret = 0;
free_desc:
	kfree(desc);
free_hash:
	crypto_free_shash(hash);
	return ret;
}

/* Keep the original 616-byte layout intact. Reference BSP appends a little
 * endian u16 voice_record_type:1=downlink, followed by two padding bytes.
 * Do not confuse a successful transport return with firmware support.
 */
static int extend_startup(u8 out[620], const u8 in[616])
{
	u32 scene, stream;
	memcpy(&scene, in + 32, 4); memcpy(&stream, in + 36, 4);
	if (scene != 13 || stream != 1) return -EINVAL;
	memcpy(out, in, 616);
	if (record_type != 1 && record_type != 2) return -EINVAL;
	out[616] = record_type; out[617] = out[618] = out[619] = 0;
	return 0;
}

static noinline int capture_startup(int scene, int stream, void *wire)
{
	int (*original)(int,int,void *) = (void *)addresses[1];
	int (*send)(u16,int,int,u32,void *,size_t,s32) = (void *)addresses[2];
	int (*startup_ref)(int,int) = (void *)addresses[4];
	int (*trigger_ref)(int,int) = (void *)addresses[5];
	u8 input[616], output[620];
	int ret;

	atomic_inc(&callbacks);
	if (!READ_ONCE(hook_active) || scene != 13 || stream != 1 ||
	    strcmp(current->comm, "native_voice_ca") || !capable(CAP_SYS_RAWIO)) {
		ret = original(scene, stream, wire); goto done;
	}
	ret = -EPERM;
	if (startup_ref(5, 0) <= 0 || trigger_ref(5, 0) <= 0 ||
	    atomic_cmpxchg(&consumed, 0, 1) != 0) goto done;
	ret = probe_kernel_read(input, wire, sizeof(input));
	if (ret) goto result;
	ret = extend_startup(output, input);
	if (ret) goto result;
	captured_bytes = sizeof(output);
	tail_written = true; tail_restored = false;
	ret = send(0, 13, 1, 4, output, sizeof(output), 750);
	ret = ret < 0 ? -EIO : 0;
result:
	WRITE_ONCE(capture_status, ret);
	pr_info("voice_capture_direction: attempt=%s bytes=%d transport_result=%d firmware_support=unverified\n",
		attempt_id, captured_bytes, ret);
done:
	atomic_dec(&callbacks);
	return ret;
}

static int patch_call(u32 expected, u32 next)
{
	int (*patch)(void *[],u32 [],int) = (void *)addresses[3];
	void *sites[] = {(void *)(text + CAPTURE_CALL_OFFSET)};
	u32 current_word, words[] = {next};
	int ret = probe_kernel_read(&current_word, sites[0], 4);
	if (ret) return ret;
	if (current_word == next) return 0;
	if (current_word != expected) return -ESTALE;
	ret = patch(sites, words, 1); /* architecture stop_machine + instruction cache synchronization */
	if (ret) return ret;
	ret = probe_kernel_read(&current_word, sites[0], 4);
	return ret ? ret : current_word == next ? 0 : -EIO;
}

static int disarm_hook(void)
{
	int ret = 0;
	mutex_lock(&control_lock);
	if (hook_active) {
		ret = patch_call(replacement, CAPTURE_ORIGINAL_BL);
		if (!ret) {
			WRITE_ONCE(hook_active, false);
			synchronize_rcu_tasks();
			if (atomic_read(&callbacks)) ret = -EBUSY;
		}
	}
	if (!ret && !atomic_read(&callbacks)) ret = restore_tail();
	mutex_unlock(&control_lock);
	return ret;
}

static void restore_guard(struct work_struct *work);
static DECLARE_DELAYED_WORK(guard, restore_guard);
static void restore_guard(struct work_struct *work)
{
	int ret = disarm_hook();
	pr_info("voice_capture_direction: attempt=%s guard_restore=%d active=%d\n", attempt_id, ret, hook_active);
	/* Keep the module reference. Userspace disarm cancels this worker before
	 * releasing it, so its own return path can never race module removal. */
}

static int disarm_set(const char *value, const struct kernel_param *param)
{
	bool requested;
	int ret = kstrtobool(value, &requested);
	if (ret || !requested) return -EINVAL;
	cancel_delayed_work_sync(&guard);
	ret = disarm_hook();
	mutex_lock(&control_lock);
	if (!ret && atomic_read(&callbacks)) ret = -EBUSY;
	if (!ret && held) {
		held = false; module_put(THIS_MODULE);
	}
	mutex_unlock(&control_lock);
	return ret;
}
static const struct kernel_param_ops disarm_ops = {.set = disarm_set};
module_param_cb(disarm, &disarm_ops, NULL, 0200);

static int __init capture_init(void)
{
	s64 delta;
	unsigned i;
	int ret;
	if (!capable(CAP_SYS_RAWIO) || strlen(attempt_id) != 32) return -EPERM;
	for (i = 0; i < 32; i++) if (!isxdigit(attempt_id[i]) || isupper(attempt_id[i])) return -EINVAL;
	ret = identity(); if (ret) return ret;
	if (record_type != 1 && record_type != 2) return -EINVAL;
	ret = inspect_tail(); if (ret) return ret;
	pr_info("voice_capture_direction: attempt=%s original_code_verified=1 activate=%d initial_tail=%u\n", attempt_id, activate, initial_tail);
	if (!activate) return 0;
	delta = (s64)(unsigned long)capture_startup - (s64)(text + CAPTURE_CALL_OFFSET);
	if ((delta & 3) || delta < -(1LL << 27) || delta >= (1LL << 27)) return -ERANGE;
	replacement = 0x94000000U | ((u32)(delta >> 2) & 0x03ffffffU);
	/* Hold until explicit disarm has joined the guard and all old call sites. */
	__module_get(THIS_MODULE); held = true; WRITE_ONCE(hook_active, true);
	ret = patch_call(CAPTURE_ORIGINAL_BL, replacement);
	/* Once a text update was attempted, an uncertain readback must retain
	 * this module and recovery path. Never return failed init and free code
	 * that a CPU might still reach. The guard also handles this case. */
	if (ret) pr_err("voice_capture_direction: install_result=%d preserve_module=1\n", ret);
	schedule_delayed_work(&guard, 30 * HZ);
	return 0;
}

static void __exit capture_exit(void)
{
	cancel_delayed_work_sync(&guard);
	WARN_ON(hook_active || atomic_read(&callbacks) || held);
}
module_init(capture_init);
module_exit(capture_exit);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("Fixed original-SIM owned downlink startup experiment; read-only by default");
