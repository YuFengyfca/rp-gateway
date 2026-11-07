/* SHA-only instrumentation receiver. No audio headers or device operations. */
#define _GNU_SOURCE
#include "voice_pcm_socket.h"

int main(int argc, char **argv)
{
	char script[1024];
	int fd, flags;

	if (argc != 6 || strcmp(argv[1], "--socket") || strcmp(argv[2], "31") ||
	    strcmp(argv[4], "80000") || geteuid() != 0)
		return 2;
	alarm(8); /* Fixture only: there is no audio/DMA ownership to interrupt. */
	fd = voice_socket_connect(argv[3], argv[5]);
	if (fd < 0)
		return 3;
	flags = fcntl(fd, F_GETFL);
	if (flags < 0 || fcntl(fd, F_SETFL, flags & ~O_NONBLOCK) || dup2(fd, STDIN_FILENO) < 0 ||
	    fcntl(STDIN_FILENO, F_SETFD, 0))
		return 4;
	if (fd != STDIN_FILENO)
		close(fd);
	snprintf(script, sizeof(script), "set -eu; sha256sum > /data/local/tmp/original-sim-native-pcm/%s/stdin.sha256; "
		"printf '%%s\\n' '{\"error\":0,\"executed\":false,\"accepted_frames\":80000,\"drained\":false,\"elapsed_ms\":0,\"cleanup_error\":0}'", argv[3]);
	execl("/system/bin/sh", "sh", "-c", script, (char *)NULL);
	return 5;
}
