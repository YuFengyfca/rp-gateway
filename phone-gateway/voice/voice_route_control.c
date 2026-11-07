// SPDX-License-Identifier: GPL-2.0
/* Bounded card0 control operations using the reviewed kernel ALSA UAPI.
 * No PCM, raw DSP IPC, recording or dialling. The caller owns snapshots and
 * recovery: a batch is ordered, not an atomic hardware transaction.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <sys/sysmacros.h>
#include <unistd.h>
#include <sound/asound.h>

#ifdef __linux__
_Static_assert(sizeof(struct snd_ctl_elem_info)==272,"ARM64 control-info ABI");
_Static_assert(sizeof(struct snd_ctl_elem_value)==1224,"ARM64 control-value ABI");
_Static_assert(SNDRV_CTL_IOCTL_ELEM_INFO==0xc1105511UL,"control-info ioctl");
_Static_assert(SNDRV_CTL_IOCTL_ELEM_READ==0xc4c85512UL,"control-read ioctl");
_Static_assert(SNDRV_CTL_IOCTL_ELEM_WRITE==0xc4c85513UL,"control-write ioctl");
#endif

struct route_name { const char *name, *values[4]; bool boolean, writable; };
static const struct route_name routes[] = {
    {"VBC_MUX_ADC0_SOURCE", {"ADC_SOURCE_IIS", "ADC_SOURCE_VBCIF"}, false, true},
    {"VBC_MUX_ADC0", {"ADC_IN_IIS0_ADC", "ADC_IN_DAC1"}, false, true},
    {"VBC_MUX_AUDRCD01", {"AUDRCD_IN_ADC0"}, false, true},
    {"VBC_MUX_AP01_DSP_RCD", {"AP01_TO_DSP_DISABLE", "AP01_TO_DSP_ENABLE"}, false, true},
    {"VBC_DUMP_POS", {"DUMP_POS_DAC0_E", "DUMP_POS_DAC1_E"}, false, true},
    {"Digital ADC In Sel", {"ADC", "DAC", "DMIC"}, false, true},
    {"Digital ADC1 In Sel", {"ADC", "DAC", "DMIC"}, false, false},
    {"S_VBC_DUMP SWITCH", {"Off", "On"}, true, true},
    {"Speaker Function", {"Off", "On"}, true, false},
    {"SPKL Mixer DACLSPKL Switch", {"Off", "On"}, true, false},
};
struct route_control {
    const struct route_name *rule;
    struct snd_ctl_elem_info info;
    unsigned int value, target;
    char text[64];
};
typedef int (*route_ioctl_fn)(int, unsigned long, void *);
static int route_sys_ioctl(int fd, unsigned long op, void *arg) { return ioctl(fd, op, arg); }
static route_ioctl_fn route_ioctl = route_sys_ioctl;

static const struct route_name *route_rule(const char *name)
{
    for (size_t i=0; i<sizeof(routes)/sizeof(routes[0]); ++i)
        if (!strcmp(routes[i].name, name)) return &routes[i];
    return NULL;
}
static bool route_allowed(const struct route_name *rule, const char *text)
{
    for (size_t i=0; i<4 && rule->values[i]; ++i)
        if (!strcmp(rule->values[i], text)) return true;
    return false;
}
static bool route_id_matches(const struct snd_ctl_elem_id *id, const char *name)
{
    return id->iface==SNDRV_CTL_ELEM_IFACE_MIXER && !id->device &&
        !id->subdevice && !id->index && memchr(id->name, 0, sizeof(id->name)) &&
        !strcmp((const char *)id->name, name);
}
static int route_info(int fd, struct snd_ctl_elem_info *info, const char *name)
{
    if (route_ioctl(fd, SNDRV_CTL_IOCTL_ELEM_INFO, info)<0) return -errno;
    if (!route_id_matches(&info->id, name) || info->count!=1 ||
        !(info->access & SNDRV_CTL_ELEM_ACCESS_READ) ||
        (info->access & (SNDRV_CTL_ELEM_ACCESS_INACTIVE|SNDRV_CTL_ELEM_ACCESS_LOCK))) return -ESTALE;
    return 0;
}
static int route_resolve(int fd, const char *name, const char *target, struct route_control *ctl)
{
    struct snd_ctl_elem_value data={0};
    int ret;
    memset(ctl,0,sizeof(*ctl));
    ctl->rule=route_rule(name);
    if (!ctl->rule || (target && (!ctl->rule->writable || !route_allowed(ctl->rule,target)))) return -EINVAL;
    ctl->info.id.iface=SNDRV_CTL_ELEM_IFACE_MIXER;
    snprintf((char *)ctl->info.id.name,sizeof(ctl->info.id.name),"%s",name);
    ret=route_info(fd,&ctl->info,name); if(ret) return ret;
    if (ctl->info.type!=(ctl->rule->boolean?SNDRV_CTL_ELEM_TYPE_BOOLEAN:SNDRV_CTL_ELEM_TYPE_ENUMERATED) ||
        (target && !(ctl->info.access & SNDRV_CTL_ELEM_ACCESS_WRITE))) return -ESTALE;
    data.id=ctl->info.id;
    if (route_ioctl(fd,SNDRV_CTL_IOCTL_ELEM_READ,&data)<0) return -errno;
    if (!route_id_matches(&data.id,name)) return -ESTALE;
    if (ctl->rule->boolean) {
        /* sc2730 sprd_mixer_get returns the raw SDAPA_S bit (1<<4).
         * This control is read-only here; all writable booleans remain 0/1. */
        if (!strcmp(name,"SPKL Mixer DACLSPKL Switch") && data.value.integer.value[0]==16)
            data.value.integer.value[0]=1;
        if (data.value.integer.value[0]<0 || data.value.integer.value[0]>1) {
            fprintf(stderr,"control %s returned boolean %ld\n",name,data.value.integer.value[0]);
            return -ERANGE;
        }
        ctl->value=(unsigned int)data.value.integer.value[0];
        snprintf(ctl->text,sizeof(ctl->text),"%s",ctl->value?"On":"Off");
        if(target) ctl->target=!strcmp(target,"On");
        return 0;
    }
    unsigned int items=ctl->info.value.enumerated.items;
    if (!items || items>64 || data.value.enumerated.item[0]>=items) return -ERANGE;
    ctl->value=data.value.enumerated.item[0];
    bool found=false;
    /* Read the selected item even if the requested value is another item. */
    for(unsigned int i=0;i<items;i++) {
        if (i!=ctl->value && !target) continue;
        struct snd_ctl_elem_info item=ctl->info;
        item.value.enumerated.item=i;
        ret=route_info(fd,&item,name);if(ret)return ret;
        if(item.type!=SNDRV_CTL_ELEM_TYPE_ENUMERATED || item.value.enumerated.items!=items ||
            !memchr(item.value.enumerated.name,0,sizeof(item.value.enumerated.name)))return -ESTALE;
        if(i==ctl->value) snprintf(ctl->text,sizeof(ctl->text),"%s",item.value.enumerated.name);
        if(target && !strcmp(item.value.enumerated.name,target)) {
            if(found)return -ESTALE;
            found=true;ctl->target=i;
        }
    }
    if(!route_allowed(ctl->rule,ctl->text))return -ESTALE;
    return target && !found ? -ENOENT : 0;
}
static int route_batch(int fd, int count, const char *const *pairs)
{
    struct route_control controls[8];
    if(count<1 || count>8)return -EINVAL;
    for(int i=0;i<count;i++) {
        for(int j=0;j<i;j++)if(!strcmp(pairs[2*i],pairs[2*j]))return -EINVAL;
        int ret=route_resolve(fd,pairs[2*i],pairs[2*i+1],&controls[i]);if(ret)return ret;
    }
    /* All names, types, counts, current values and targets were validated
     * before the first write. A later driver failure is still partial. */
    for(int i=0;i<count;i++) {
        struct snd_ctl_elem_value data={0};
        struct route_control *ctl=&controls[i];
        data.id=ctl->info.id;
        if(ctl->rule->boolean)data.value.integer.value[0]=ctl->target;
        else data.value.enumerated.item[0]=ctl->target;
        if(route_ioctl(fd,SNDRV_CTL_IOCTL_ELEM_WRITE,&data)<0)return -errno;
        memset(&data,0,sizeof(data));data.id=ctl->info.id;
        if(route_ioctl(fd,SNDRV_CTL_IOCTL_ELEM_READ,&data)<0)return -errno;
        if(!route_id_matches(&data.id,ctl->rule->name) ||
            (ctl->rule->boolean ? data.value.integer.value[0]!=(long)ctl->target :
             data.value.enumerated.item[0]!=ctl->target))return -EIO;
    }
    return 0;
}
#ifndef ROUTE_CONTROL_TEST
int main(int argc,char **argv)
{
    struct snd_ctl_card_info card={0};struct stat st;int ret=-EINVAL,fd=-1;
    bool get=argc==3 && !strcmp(argv[1],"--get");
    bool get_batch=argc>=3 && argc<=12 && !strcmp(argv[1],"--get-batch");
    bool set=argc>=4 && argc<=18 && !(argc%2) && !strcmp(argv[1],"--set-batch");
    if(!get && !get_batch && !set)return 2;
    if(geteuid()!=0)return 2;
    fd=open("/dev/snd/controlC0",(set?O_RDWR:O_RDONLY)|O_CLOEXEC|O_NOFOLLOW);
    if(fd<0)goto done;
    /* TYH211U's dynamically allocated controlC0 is 116:2, not the usual
     * statically assigned minor 0. Keep this target-specific identity. */
    if(fstat(fd,&st) || !S_ISCHR(st.st_mode) || st.st_rdev!=makedev(116,2))goto done;
    if(route_ioctl(fd,SNDRV_CTL_IOCTL_CARD_INFO,&card)<0 || card.card!=0 ||
       !memchr(card.id,0,sizeof(card.id)) || strcmp((const char *)card.id,"sprdphonesc2730"))goto done;
    if(get_batch) {
        struct route_control controls[10];
        for(int i=2;i<argc;i++) {
            ret=route_resolve(fd,argv[i],NULL,&controls[i-2]);if(ret)goto done;
            for(int j=2;j<i;j++)if(!strcmp(argv[i],argv[j])){ret=-EINVAL;goto done;}
        }
        for(int i=2;i<argc;i++)if(printf("%s %s\n",argv[i],controls[i-2].text)<0){ret=-EIO;goto done;}
    }else if(get) {
        struct route_control ctl;
        ret=route_resolve(fd,argv[2],NULL,&ctl);
        if(!ret && printf("%s\n",ctl.text)<0)ret=-EIO;
    }else ret=route_batch(fd,(argc-2)/2,(const char *const *)(argv+2));
done:
    if(fd>=0 && close(fd)<0 && !ret)ret=-errno;
    if(ret)fprintf(stderr,"route-control failed: %d\n",ret);
    return ret?3:0;
}
#endif
