#ifdef XHB_RENDER
/* Own synthetic buffers only. No readback of a desktop or other window. */
#include <err.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#ifdef __ANDROID__
#include <EGL/egl.h>
#include <GLES2/gl2.h>
#else
/* V10 Lite provides the runtime libraries without development headers. */
typedef void *EGLDisplay,*EGLConfig,*EGLContext,*EGLSurface;
typedef unsigned long Window;
extern void *XOpenDisplay(const char *);
extern int XDefaultScreen(void *), XDisplayWidth(void *,int), XDisplayHeight(void *,int);
extern Window XRootWindow(void *,int), XCreateSimpleWindow(void *,Window,int,int,unsigned,unsigned,unsigned,unsigned long,unsigned long);
extern void *XDefaultVisual(void *,int);
extern unsigned long XVisualIDFromVisual(void *);
extern int XStoreName(void *,Window,const char *), XMapRaised(void *,Window), XSync(void *,int);
extern int XDestroyWindow(void *,Window), XCloseDisplay(void *);
extern void *XGetImage(void *,Window,int,int,unsigned,unsigned,unsigned long,int);
extern unsigned long XGetPixel(void *,int,int);
extern int XDestroyImage(void *);
extern int XCheckWindowEvent(void *,Window,long,void *), XSelectInput(void *,Window,long);
extern EGLDisplay eglGetDisplay(void *);
extern unsigned eglInitialize(EGLDisplay,int *,int *);
extern unsigned eglChooseConfig(EGLDisplay,const int *,EGLConfig *,int,int *);
extern unsigned eglGetConfigAttrib(EGLDisplay,EGLConfig,int,int *);
extern EGLSurface eglCreatePbufferSurface(EGLDisplay,EGLConfig,const int *);
extern EGLSurface eglCreateWindowSurface(EGLDisplay,EGLConfig,Window,const int *);
extern EGLContext eglCreateContext(EGLDisplay,EGLConfig,EGLContext,const int *);
extern unsigned eglMakeCurrent(EGLDisplay,EGLSurface,EGLSurface,EGLContext);
extern unsigned eglSwapBuffers(EGLDisplay,EGLSurface), eglDestroySurface(EGLDisplay,EGLSurface);
extern unsigned eglDestroyContext(EGLDisplay,EGLContext),eglTerminate(EGLDisplay);
extern int eglGetError(void);
extern void glClearColor(float,float,float,float),glClear(unsigned),glFinish(void),glEnable(unsigned),glDisable(unsigned);
extern void glScissor(int,int,int,int),glReadPixels(int,int,int,int,unsigned,unsigned,void *);
extern unsigned glGetError(void);
extern const unsigned char *glGetString(unsigned);
#define EGL_SURFACE_TYPE 0x3033
#define EGL_WINDOW_BIT 4
#define EGL_PBUFFER_BIT 1
#define EGL_RED_SIZE 0x3024
#define EGL_GREEN_SIZE 0x3023
#define EGL_BLUE_SIZE 0x3022
#define EGL_RENDERABLE_TYPE 0x3040
#define EGL_OPENGL_ES2_BIT 4
#define EGL_NATIVE_VISUAL_ID 0x302e
#define EGL_WIDTH 0x3057
#define EGL_HEIGHT 0x3056
#define EGL_CONTEXT_CLIENT_VERSION 0x3098
#define EGL_NONE 0x3038
#define GL_VENDOR 0x1f00
#define GL_RENDERER 0x1f01
#define GL_VERSION 0x1f02
#define GL_COLOR_BUFFER_BIT 0x4000
#define GL_SCISSOR_TEST 0x0c11
#define GL_RGBA 0x1908
#define GL_UNSIGNED_BYTE 0x1401
#endif
static int64_t ns(void)
{
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC,&t)) err(2,"clock");
    return t.tv_sec*1000000000LL+t.tv_nsec;
}
#define VERIFY(e) do { if (!(e)) errx(2,"%s error=%x",#e,eglGetError()); } while (0)
static void draw(int red)
{
    glClearColor(red,0,!red,1);
    glClear(GL_COLOR_BUFFER_BIT);
    glEnable(GL_SCISSOR_TEST);
    for (int i=0;i<32;i++) {
        glScissor(i*20,0,10,80);
        glClearColor(0,1,0,1);
        glClear(GL_COLOR_BUFFER_BIT);
    }
    glDisable(GL_SCISSOR_TEST);
    glFinish();
    unsigned char pixel[4];
    glReadPixels(320,180,1,1,GL_RGBA,GL_UNSIGNED_BYTE,pixel);
    VERIFY(!glGetError() && pixel[red?0:2]==255 && !pixel[1] && !pixel[red?2:0]);
}
#ifndef __ANDROID__
static void confirm(void *xd,Window w,int red)
{
    XSync(xd,0);
    void *image=XGetImage(xd,w,320,180,1,1,~0UL,2);
    VERIFY(image);
    unsigned long rgb=XGetPixel(image,0,0)&0xffffff;
    XDestroyImage(image);
    VERIFY(rgb==(red?0xff0000:0xff));
}
#endif
int main(int argc,char **argv)
{
    alarm(32);
    int visible=argc==2 && !strcmp(argv[1],"visible");
    void *xd=NULL;
    int64_t begin=ns();
#ifdef __ANDROID__
    if (visible) return 2;
#else
    xd=XOpenDisplay(NULL);
    VERIFY(xd);
    int screen=XDefaultScreen(xd);
    Window w=0;
#endif
    EGLDisplay d=eglGetDisplay(xd);
    VERIFY(d);
    int major,minor,n;
    VERIFY(eglInitialize(d,&major,&minor));
    int64_t ready=ns();
    int attrs[]={EGL_SURFACE_TYPE,visible?EGL_WINDOW_BIT:EGL_PBUFFER_BIT,EGL_RED_SIZE,8,EGL_GREEN_SIZE,8,
                 EGL_BLUE_SIZE,8,EGL_RENDERABLE_TYPE,EGL_OPENGL_ES2_BIT,EGL_NONE};
    EGLConfig choices[256],cfg;
    VERIFY(eglChooseConfig(d,attrs,choices,256,&n) && n>0);
    cfg=choices[0];
    EGLSurface s;
    int size[]={EGL_WIDTH,640,EGL_HEIGHT,360,EGL_NONE};
#ifndef __ANDROID__
    if (visible) {
        int x=XDisplayWidth(xd,screen)/2-320,y=XDisplayHeight(xd,screen)/2-180;
        unsigned long visual=XVisualIDFromVisual(XDefaultVisual(xd,screen));
        for (int i=0;i<n;i++) {
            int id;
            if (eglGetConfigAttrib(d,choices[i],EGL_NATIVE_VISUAL_ID,&id) && (unsigned)id==visual) {
                cfg=choices[i];
                break;
            }
        }
        w=XCreateSimpleWindow(xd,XRootWindow(xd,screen),x,y,640,360,0,0,0);
        XStoreName(xd,w,"XHB synthetic display");
        XSelectInput(xd,w,4L);
        XMapRaised(xd,w);XSync(xd,0);usleep(400000);
        s=eglCreateWindowSurface(d,cfg,w,NULL);
    } else
#endif
    s=eglCreatePbufferSurface(d,cfg,size);
    VERIFY(s);
    int context[]={EGL_CONTEXT_CLIENT_VERSION,2,EGL_NONE};
    EGLContext c=eglCreateContext(d,cfg,NULL,context);
    VERIFY(c && eglMakeCurrent(d,s,s,c));
    printf("INFO\t%s\t%s\t%s\n",glGetString(GL_VENDOR),glGetString(GL_RENDERER),glGetString(GL_VERSION));
    printf("INIT %lld %lld\n",(long long)(ready-begin),(long long)(ns()-ready));
    fflush(stdout);
    for (int i=0;i<60;i++) {
        int64_t t=ns();
        draw(i%2);
        int64_t rendered=ns();
#ifndef __ANDROID__
        if (visible) {
            VERIFY(eglSwapBuffers(d,s));
            confirm(xd,w,i%2);
        }
#endif
        printf("FRAME %d %lld %lld %lld\n",i,(long long)t,(long long)rendered,(long long)ns());
        fflush(stdout);
        if (visible) usleep(16000);
    }
#ifndef __ANDROID__
    if (visible) {
        long event[32];
        printf("INPUT_READY %lu\n",w);fflush(stdout);
        int64_t stop=ns()+8000000000LL;
        while (!XCheckWindowEvent(xd,w,4L,event)) {
            if (ns()>stop) errx(2,"no click");
            usleep(500);
        }
        int64_t received=ns();
        draw(0);VERIFY(eglSwapBuffers(d,s));confirm(xd,w,0);
        printf("CLICK %lld %lld\n",(long long)received,(long long)ns());
        fflush(stdout);
        usleep(350000);
    }
#endif
    eglMakeCurrent(d,NULL,NULL,NULL);
    eglDestroyContext(d,c);
    eglDestroySurface(d,s);
    eglTerminate(d);
#ifndef __ANDROID__
    if (visible) XDestroyWindow(xd,w);
    XCloseDisplay(xd);
#endif
    puts("DONE");
    return 0;
}
#endif
