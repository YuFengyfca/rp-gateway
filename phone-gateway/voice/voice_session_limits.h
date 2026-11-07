/* SPDX-License-Identifier: GPL-2.0 */
#ifndef ORIGINAL_SIM_VOICE_SESSION_LIMITS_H
#define ORIGINAL_SIM_VOICE_SESSION_LIMITS_H

/* The call profile keeps the proven format and ring sizes. These are failure
 * guards, not a buffer allocation: normal release follows call/socket closure.
 * Diagnostic builds retain their original short limits and binary artifacts.
 */
#ifdef ORIGINAL_SIM_CALL_SESSION
#define VOICE_PROFILE_MODULE_NAME "original_sim_call"
#define VOICE_PROFILE_STREAM_SECONDS 7200U
#define VOICE_PROFILE_ENDPOINT_SECONDS 7380U
#define VOICE_PROFILE_HELPER_MS (VOICE_PROFILE_STREAM_SECONDS * 1000U + 8000U)
#else
#define VOICE_PROFILE_MODULE_NAME "original_sim_voice"
#define VOICE_PROFILE_STREAM_SECONDS 5U
#define VOICE_PROFILE_ENDPOINT_SECONDS 60U
#define VOICE_PROFILE_HELPER_MS 8000U
#endif

#define VOICE_PROFILE_STREAM_FRAMES (16000U * VOICE_PROFILE_STREAM_SECONDS)
#define VOICE_PROFILE_ENDPOINT_MS (VOICE_PROFILE_ENDPOINT_SECONDS * 1000U)

#endif
