// SPDX-License-Identifier: GPL-2.0
/* Fixed per-attempt metadata only. Included by the diagnostic capture builder.
 * Existing names never overwrite; each link publishes an already complete file.
 * The final request is published only after preceding configuration markers.
 */
static bool marker_name_allowed(const char *name) {
    return name && (!strcmp(name,"early-capture-configured") || !strcmp(name,"early-capture-permit") ||
                    !strcmp(name,"early-check-request") || !strcmp(name,"warm-capture-permit"));
}
static int marker_publish(int count,char **names,const char *attempt) {
    char directory[192],owner[256],text[64],pending[96],payload[34];struct stat st,before;
    int dir=-1,fd=-1,ret=3;bool created=false;
    if(getuid()!=0 || geteuid()!=0 || !preparing_nonce(attempt) || count<1 || count>3)return 2;
    for(int i=0;i<count;i++) {
        if(!marker_name_allowed(names[i]))return 2;
        for(int j=0;j<i;j++)if(!strcmp(names[i],names[j]))return 2;
        if(!strcmp(names[i],"early-check-request") && (count!=3 || i!=2 ||
           strcmp(names[0],"early-capture-configured") || strcmp(names[1],"early-capture-permit")))return 2;
        if(!strcmp(names[i],"warm-capture-permit") && count!=1)return 2;
    }
    snprintf(directory,sizeof(directory),"/data/local/tmp/original-sim-native-voice/%s",attempt);
    if(lstat(directory,&before) || !S_ISDIR(before.st_mode) || before.st_uid!=0 || (before.st_mode&07777)!=0700)return 3;
    dir=open(directory,O_RDONLY|O_DIRECTORY|O_CLOEXEC|O_NOFOLLOW);if(dir<0)goto out;
    if(fstat(dir,&st) || st.st_dev!=before.st_dev || st.st_ino!=before.st_ino)goto out;
    snprintf(owner,sizeof(owner),"%s/owner",directory);
    if(preparing_private_text(owner,text,sizeof(text)) || strcmp(text,attempt))goto out;
    snprintf(payload,sizeof(payload),"%s\n",attempt);
    /* Preflight every destination before publishing any of this batch. */
    for(int i=0;i<count;i++) {
        snprintf(pending,sizeof(pending),"%s.publish-pending",names[i]);
        if(!fstatat(dir,names[i],&st,AT_SYMLINK_NOFOLLOW) || errno!=ENOENT)goto out;
        if(!fstatat(dir,pending,&st,AT_SYMLINK_NOFOLLOW) || errno!=ENOENT)goto out;
    }
    for(int i=0;i<count;i++) {
        snprintf(pending,sizeof(pending),"%s.publish-pending",names[i]);
        fd=openat(dir,pending,O_WRONLY|O_CREAT|O_EXCL|O_CLOEXEC|O_NOFOLLOW,0600);if(fd<0)goto out;created=true;
        if(fstat(fd,&st) || !S_ISREG(st.st_mode) || st.st_uid!=0 || (st.st_mode&07777)!=0600)goto out;
        size_t written=0;
        while(written<33) {
            ssize_t bytes=write(fd,payload+written,33-written);
            if(bytes<0 && errno==EINTR)continue;
            if(bytes<=0)goto out;
            written+=(size_t)bytes;
        }
        if(fsync(fd))goto out;
        if(close(fd)){fd=-1;goto out;}fd=-1;
        if(linkat(dir,pending,dir,names[i],0))goto out;
        if(unlinkat(dir,pending,0))goto out;created=false;
    }
    printf("{\"phase\":\"native-call-markers-published\",\"attempt\":\"%s\",\"count\":%d,\"uptimeMs\":%llu,\"pcmOpened\":false}\n",attempt,count,(unsigned long long)dump_now());fflush(stdout);
    ret=0;
out:
    if(fd>=0)close(fd);
    if(created && dir>=0)unlinkat(dir,pending,0);
    if(dir>=0)close(dir);
    return ret;
}
