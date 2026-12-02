#ifndef GSY_VIDEO_INPUT_H
#define GSY_VIDEO_INPUT_H

struct video_input;

/* Own the camera, ISP, MPI and VI channel 0 until close. */
struct video_input *video_input_open(unsigned width, unsigned height);
void video_input_close(struct video_input *input);

#endif
