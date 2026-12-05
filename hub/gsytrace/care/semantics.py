"""Validate a language model's confirmation of camera absence."""
import json


VERIFY_EMPTY = (
    '根据输入的一条观察记录核对条件。条件：画面清晰可判读，观察区域空无一人。'
    '满足条件输出1，否则输出0，只输出一个数字。'
    '例：画面清楚，监测区域内始终没有检测到人→1；摄像头断开，无法确认人数→0；画面里有人→0。'
)


def verify_empty(annotation, generate):
    if not isinstance(annotation, str) or not 1 <= len(annotation.strip()) <= 600:
        return False
    if '<|' in annotation:
        return False
    observation = json.dumps({'observation': annotation}, ensure_ascii=False)
    reply = generate(VERIFY_EMPTY, observation)
    return isinstance(reply, str) and len(reply) <= 32 and reply.strip() == '1'
