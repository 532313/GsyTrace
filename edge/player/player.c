#define _GNU_SOURCE
#include "lvgl.h"
#include "platform.h"
#include <alsa/asoundlib.h>
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <linux/fb.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

enum { W=160, H=90, RATE=16000, FPS=10, NSAMP=1600, RGB=W*H*2,
       RECORD=8+RGB+NSAMP*2, HEADER=32, LEFT=80, TOP=16 };
enum phase { IDLE, FETCHING, PLAYING, FINISHED, FAILED };
static struct {
    enum phase phase;
    char directory[64], url[128], clip[128], micfile[128];
    FILE *log;
    int bench, mic, stage, error, count, base, written, seen, last;
    pid_t fetch_pid, mic_pid;
    uint64_t request, first, recent, offset, max_skew, flushes;
    uint8_t *blob, *fb;
    size_t size, fb_size, stride, fb_base;
    snd_pcm_t *pcm;
    lv_obj_t *canvas, *bar, *status;
} s;
static uint16_t pixels[W*H] __attribute__((aligned(16)));

static uint64_t now_us(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC,&t);
    return (uint64_t)t.tv_sec*1000000+t.tv_nsec/1000;
}
static uint32_t u32(const void *p) { uint32_t v; memcpy(&v,p,4); return v; }
static uint64_t u64(const void *p) { uint64_t v; memcpy(&v,p,8); return v; }
static const uint8_t *slot(int index) { return s.blob+HEADER+(size_t)index*RECORD; }
static void close_audio(void) {
    if(s.pcm) { snd_pcm_drop(s.pcm); snd_pcm_close(s.pcm); s.pcm=NULL; }
}
static void release_clip(void) {
    if(s.blob) munmap(s.blob,s.size);
    s.blob=NULL;
    s.size=0;
    s.count=0;
    s.offset=0;
}
static void fail(const char *message) {
    close_audio(); s.phase=FAILED; s.error=1;
    fprintf(stderr,"M6_ERROR %s\n",message);
    fprintf(s.log,"ERROR %s\n",message);
    lv_label_set_text(s.status,"Playback failed - see log");
    if(s.bench) raise(SIGTERM);
}
static int map_fb(void) {
    int fd=open(UI_BOARD_FB,O_RDONLY);
    struct fb_fix_screeninfo f;
    struct fb_var_screeninfo v;
    if(fd<0) return -1;
    if(ioctl(fd,FBIOGET_FSCREENINFO,&f)<0 || ioctl(fd,FBIOGET_VSCREENINFO,&v)<0 ||
       v.bits_per_pixel!=16 || v.xres!=320 || v.yres!=240) { close(fd);return -1; }
    s.stride=f.line_length; s.fb_size=f.smem_len;
    s.fb_base=(size_t)(v.yoffset+TOP)*s.stride+(v.xoffset+LEFT)*2;
    if(s.fb_base+(H-1)*s.stride+W*2>s.fb_size) {close(fd);return -1;}
    s.fb=mmap(NULL,s.fb_size,PROT_READ,MAP_SHARED,fd,0);
    close(fd);
    return s.fb==MAP_FAILED ? -1 : 0;
}
static void counted_flush(lv_event_t *event) {
    (void)event; ++s.flushes;
}
static int load_clip(void) {
    int fd=open(s.clip,O_RDONLY);
    struct stat st;
    uint8_t hdr[HEADER];
    if(fd<0) return -1;
    if(fstat(fd,&st)<0 || read(fd,hdr,HEADER)!=HEADER || memcmp(hdr,"GSY6",4) ||
       u32(hdr+4)!=W || u32(hdr+8)!=H || u32(hdr+12)!=RATE || u32(hdr+20)!=FPS) {
        close(fd);return -1;
    }
    uint32_t n=u32(hdr+16);
    if(n<FPS || n>30*FPS || st.st_size!=HEADER+(off_t)n*RECORD) {close(fd);return -1;}
    size_t size=(size_t)st.st_size;
    void *p=mmap(NULL,size,PROT_READ,MAP_PRIVATE,fd,0);
    close(fd);
    if(p==MAP_FAILED) return -1;
    s.blob=p; s.size=size; s.count=(int)n; s.offset=u64(hdr+24);
    lv_slider_set_range(s.bar,0,s.count-1);
    lv_obj_remove_state(s.bar,LV_STATE_DISABLED);
    return 0;
}
static int start_audio(void) {
    int rc=snd_pcm_open(&s.pcm,"plughw:0,0",SND_PCM_STREAM_PLAYBACK,0);
    if(rc>=0) rc=snd_pcm_set_params(s.pcm,SND_PCM_FORMAT_S16_LE,
        SND_PCM_ACCESS_RW_INTERLEAVED,1,RATE,1,160000);
    if(rc>=0) rc=snd_pcm_nonblock(s.pcm,1);
    if(rc<0) fprintf(s.log,"ALSA %s\n",snd_strerror(rc));
    return rc;
}
static void start_at(int index, const char *reason, uint64_t requested) {
    close_audio();
    s.base=index; s.last=-1; s.seen=0; s.first=0; s.max_skew=0;
    s.written=0; s.request=requested;
    if(start_audio()<0) { fail("open/configure PCM");return; }
    s.phase=PLAYING;
    fprintf(s.log,"START %s slot=%d monotonic_us=%" PRIu64 "\n",reason,index,requested);
    lv_label_set_text(s.status,reason);
}
static int record_mic(void) {
    pid_t pid=fork();
    if(pid<0) return -1;
    if(pid==0) {
        execlp("arecord","arecord","-q","-D","plughw:0,0","-f","S16_LE","-r","16000",
               "-c","2","-d","10","-t","wav",s.micfile,(char *)NULL);
        _exit(127);
    }
    s.mic_pid=pid;
    fprintf(s.log,"MIC pid=%d start_us=%" PRIu64 "\n",(int)s.mic_pid,now_us());
    return 0;
}
static void stop_fetch(void) {
    if(s.fetch_pid<=0) return;
    /* The download is disposable. Kill it even if it has not executed wget yet. */
    kill(s.fetch_pid,SIGKILL);
    while(waitpid(s.fetch_pid,NULL,0)<0 && errno==EINTR) {}
    s.fetch_pid=0;
    unlink(s.clip);
}
static void play(lv_event_t *e) {
    (void)e;
    s.request=now_us();
    stop_fetch();
    close_audio();
    release_clip();
    lv_obj_add_state(s.bar,LV_STATE_DISABLED);
    lv_slider_set_value(s.bar,0,LV_ANIM_OFF);
    memset(pixels,0,sizeof(pixels));
    lv_obj_invalidate(s.canvas);
    if(unlink(s.clip)<0 && errno!=ENOENT) {fail("remove previous clip");return;}
    s.fetch_pid=fork();
    if(s.fetch_pid==0) {
        execlp("wget","wget","-q","-O",s.clip,s.url,(char *)NULL);
        _exit(127);
    }
    if(s.fetch_pid<0) {s.fetch_pid=0;fail("fork wget");return;}
    s.phase=FETCHING; lv_label_set_text(s.status,"Loading original...");
}
static void stop(lv_event_t *e) {
    (void)e;stop_fetch();close_audio();s.phase=IDLE;
    lv_label_set_text(s.status,"Stopped");
}
static void seek(lv_event_t *e) {
    (void)e;
    if(s.blob) start_at(lv_slider_get_value(s.bar),"Seek",now_us());
}
static void save_frame(const char *name) {
    char path[160];
    snprintf(path,sizeof(path),"%s/%s.rgb",s.directory,name);
    FILE *f=fopen(path,"wb");
    if(!f) {fail("snapshot open");return;}
    int bad=0;
    for(int y=0;y<H;y++)
        if(fwrite(s.fb+s.fb_base+(size_t)y*s.stride,1,W*2,f)!=W*2) bad=1;
    if(fclose(f) || bad) fail("snapshot write");
}
static void show(int index, int played) {
    const uint8_t *rec=slot(index);
    uint64_t before=s.flushes;
    memcpy(pixels,rec+8,RGB);
    lv_obj_invalidate(s.canvas);
    if(!lv_obj_has_state(s.bar,LV_STATE_PRESSED)) lv_slider_set_value(s.bar,index,LV_ANIM_OFF);
    lv_refr_now(NULL);
    uint64_t displayed=now_us();
    for(int y=0;y<H;y++) {
        if(memcmp(s.fb+s.fb_base+(size_t)y*s.stride,rec+8+(size_t)y*W*2,W*2)) {
            fail("fb0 readback differs from RGB565");return;
        }
    }
    if(s.flushes==before) {fail("no display flush");return;}
    snd_pcm_sframes_t delay=0;
    if(snd_pcm_delay(s.pcm,&delay)==0 && delay>=0 && delay<=s.written)
        played=s.written-(int)delay;
    uint64_t audio=s.offset+(uint64_t)s.base*100000+(uint64_t)played*1000000/RATE;
    int64_t skew=(int64_t)audio-(int64_t)u64(rec);
    uint64_t absolute=(uint64_t)llabs(skew);
    if(absolute>s.max_skew) s.max_skew=absolute;
    fprintf(s.log,"FRAME %d %" PRIu64 " %" PRIu64 " %" PRIu64 " %" PRId64 "\n",
            index,displayed,u64(rec),audio,skew);
    if(s.seen==0) {
        s.first=displayed;
        fprintf(s.log,"FIRST slot=%d wait_ms=%.2f source_us=%" PRIu64 "\n",
                index,(displayed-s.request)/1000.,u64(rec));
        save_frame(s.base?"seek":"first");
    }
    s.seen++;s.last=index;s.recent=displayed;
}
static void summary(void) {
    double fps=s.seen>1 && s.recent>s.first?(s.seen-1)*1000000./(s.recent-s.first):0;
    fprintf(s.log,"END base=%d shown=%d expected=%d fb_fps=%.3f max_av_ms=%.3f samples=%d\n",
            s.base,s.seen,s.count-s.base,fps,s.max_skew/1000.,s.written);
    close_audio();s.phase=FINISHED;lv_label_set_text(s.status,"Finished");
}
static int feed(void) {
    int total=(s.count-s.base)*NSAMP;
    snd_pcm_sframes_t avail=snd_pcm_avail_update(s.pcm);
    if(avail==-EPIPE && s.written==total) return total;
    if(avail<0) return (int)avail;
    while(avail>0 && s.written<total) {
        int within=s.written%NSAMP;
        int amount=NSAMP-within;
        if(amount>avail) amount=(int)avail;
        const uint8_t *src=slot(s.base+s.written/NSAMP)+8+RGB+2*within;
        snd_pcm_sframes_t n=snd_pcm_writei(s.pcm,src,(snd_pcm_uframes_t)amount);
        if(n==-EAGAIN || n==0) break;
        if(n<0) return (int)n;
        s.written+=(int)n;avail-=n;
    }
    /* Explicit start also handles a seek to the very last 100-ms slot. */
    if(snd_pcm_state(s.pcm)==SND_PCM_STATE_PREPARED && s.written>0) {
        int rc=snd_pcm_start(s.pcm);if(rc<0) return rc;
    }
    snd_pcm_sframes_t delay;
    int rc=snd_pcm_delay(s.pcm,&delay);
    if(rc==-EPIPE && s.written==total) return total;
    if(rc<0) return rc;
    if(delay<0) delay=0;
    return delay>s.written?0:s.written-(int)delay;
}
static void tick(lv_timer_t *timer) {
    (void)timer;
    if(s.phase==FETCHING) {
        int result;
        pid_t done=waitpid(s.fetch_pid,&result,WNOHANG);
        if(done<0 && errno==EINTR) return;
        if(done==0) {
            if(now_us()-s.request>150000000) {stop_fetch();fail("download timeout");}
            return;
        }
        s.fetch_pid=0;
        if(done<0 || !WIFEXITED(result) || WEXITSTATUS(result) || load_clip()<0) {
            unlink(s.clip);
            fail("download or clip format");return;
        }
        if(s.mic && !s.mic_pid && record_mic()<0) {fail("fork arecord");return;}
        start_at(0,"Play",s.request);
    }
    if(s.phase!=PLAYING) return;
    int played=feed();
    if(played<0) {fprintf(s.log,"PCM %s\n",snd_strerror(played));fail("PCM write/clock");return;}
    int index=s.base+played/NSAMP;
    if(index>=s.count) index=s.count-1;
    if(index!=s.last) show(index,played);
    if(s.phase!=PLAYING) return;
    if(s.bench && s.stage==1 && index>=10 && s.count>12) {
        s.stage=2;
        lv_slider_set_value(s.bar,s.count*2/3,LV_ANIM_OFF);
        lv_obj_send_event(s.bar,LV_EVENT_RELEASED,NULL);
        return;
    }
    if(played>=(s.count-s.base)*NSAMP) {
        summary();
        if(s.bench && s.stage==0) {s.stage=1;start_at(0,"Replay",now_us());}
        else if(s.bench) raise(SIGTERM);
    }
}
static void button(lv_obj_t *parent,const char *title,int x,lv_event_cb_t cb) {
    lv_obj_t *b=lv_button_create(parent);lv_obj_set_size(b,95,40);lv_obj_set_pos(b,x,185);
    lv_obj_t *label=lv_label_create(b);lv_label_set_text(label,title);lv_obj_center(label);
    lv_obj_add_event_cb(b,cb,LV_EVENT_CLICKED,NULL);
}
int main(int argc,char **argv) {
    struct in_addr host;
    char *end=NULL;
    if(argc<3 || argc>5 || inet_pton(AF_INET,argv[1],&host)!=1) return 2;
    long port=strtol(argv[2],&end,10);
    if(*end || port<=0 || port>65535) return 2;
    for(int i=3;i<argc;i++) {
        if(!strcmp(argv[i],"bench")) s.bench=1;
        else if(!strcmp(argv[i],"mic")) s.mic=1;
        else return 2;
    }
    strcpy(s.directory,"/tmp/gsy-player-XXXXXX");
    if(!mkdtemp(s.directory)) return 1;
    snprintf(s.url,sizeof(s.url),"http://%s:%ld/clip",argv[1],port);
    snprintf(s.clip,sizeof(s.clip),"%s/clip.bin",s.directory);
    snprintf(s.micfile,sizeof(s.micfile),"%s/mic.wav",s.directory);
    char logpath[128]; snprintf(logpath,sizeof(logpath),"%s/play.log",s.directory);
    s.log=fopen(logpath,"w");if(!s.log) return 1;
    setvbuf(s.log,NULL,_IOLBF,0);printf("RESULTS %s\n",s.directory);fflush(stdout);
    if(ui_platform_init(UI_BOARD_FB,UI_BOARD_TOUCH)<0 || map_fb()<0) return 1;
    lv_display_add_event_cb(lv_display_get_default(),counted_flush,LV_EVENT_FLUSH_FINISH,NULL);
    lv_obj_t *screen=lv_screen_active();
    s.canvas=lv_canvas_create(screen);lv_canvas_set_buffer(s.canvas,pixels,W,H,LV_COLOR_FORMAT_RGB565);
    lv_obj_set_pos(s.canvas,LEFT,TOP);
    s.status=lv_label_create(screen);lv_label_set_text(s.status,"Ready");lv_obj_set_pos(s.status,18,113);
    s.bar=lv_slider_create(screen);lv_obj_set_size(s.bar,280,16);lv_obj_set_pos(s.bar,20,152);
    lv_obj_add_state(s.bar,LV_STATE_DISABLED);
    lv_obj_add_event_cb(s.bar,seek,LV_EVENT_RELEASED,NULL);
    button(screen,"Play",44,play);button(screen,"Stop",180,stop);
    lv_refr_now(NULL);
    if(!lv_timer_create(tick,5,NULL)) return 1;
    if(s.bench) play(NULL);
    ui_platform_run();
    stop_fetch();close_audio();
    if(s.mic_pid>0) {
        int status=0;
        if(waitpid(s.mic_pid,&status,0)<0 || !WIFEXITED(status) || WEXITSTATUS(status)) s.error=1;
    }
    release_clip();
    munmap(s.fb,s.fb_size);ui_platform_close();fclose(s.log);
    printf("RESULTS %s exit=%d\n",s.directory,s.error);
    return s.error;
}
