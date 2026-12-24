import os
import random
import logging
import time
import threading
from collections import defaultdict
from io import BytesIO
from datetime import datetime

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from PIL import Image, ImageOps, ImageFilter
from image_utils import IMAGE_EXTENSIONS, open_image, ensure_rgb, save_for_display, encode_image_for_publish
from safe_files import MissingPath, UnsafePath, iter_regular_files, open_regular

logger = logging.getLogger(__name__)

_tz = 'Asia/Shanghai'
scheduler = BackgroundScheduler(timezone=_tz)

# 同一 email 的 schedule 串行执行，避免并发 login 互踢 token
_email_locks = defaultdict(threading.Lock)

_images_dir = '/images'
_SYSTEM_EXCLUDED_DIRS = {
    '@eaDir', '@Recycle', '#recycle', '.recycle',
    '.thumbnails', '.synology_thumbnails', 'thumbs',
    '.DS_Store', '__MACOSX', 'Thumbs.db',
}


def init_scheduler(app):
    global _images_dir, _tz
    _images_dir = app.config.get('IMAGES_DIR', '/images')

    _tz = os.environ.get('TZ', 'Asia/Shanghai')
    scheduler.configure(timezone=_tz)
    scheduler.start()

    from database import get_all_schedules
    loaded = 0
    for schedule in get_all_schedules():
        if schedule['enabled']:
            add_job(schedule)
            loaded += 1

    logger.info(f'Scheduler started (tz={_tz}), loaded {loaded} job(s).')


def add_job(schedule):
    try:
        hour, minute = schedule['schedule_time'].split(':')
        trigger = CronTrigger(hour=int(hour), minute=int(minute), timezone=_tz)
        scheduler.add_job(
            execute_schedule,
            trigger,
            args=[schedule['id']],
            id=f"schedule_{schedule['id']}",
            replace_existing=True,
            misfire_grace_time=3600,
        )
        job = scheduler.get_job(f"schedule_{schedule['id']}")
        next_run = job.next_run_time.isoformat() if job and job.next_run_time else 'unknown'
        logger.info(
            f"Job added: schedule {schedule['id']} ('{schedule.get('name', '')}') "
            f"at {schedule['schedule_time']} tz={_tz} → next run: {next_run}"
        )
    except Exception as e:
        from transport_crypto import redact_text
        logger.error(f"Failed to add job for schedule {schedule['id']}: {redact_text(e)}")


def remove_job(schedule_id):
    job_id = f'schedule_{schedule_id}'
    try:
        if scheduler.get_job(job_id):
            scheduler.remove_job(job_id)
            logger.info(f'Job removed: {job_id}')
    except Exception as e:
        logger.error(f'Failed to remove job {job_id}: {e}')


def get_scheduler_status():
    """返回调度器运行状态及所有注册 job 的信息，用于调试。"""
    jobs = []
    try:
        for job in scheduler.get_jobs():
            next_run = job.next_run_time.isoformat() if job.next_run_time else None
            jobs.append({
                'id': job.id,
                'name': job.name,
                'next_run': next_run,
                'trigger': str(job.trigger),
            })
    except Exception as e:
        logger.error(f'get_scheduler_status error: {e}')

    return {
        'running': scheduler.running,
        'timezone': _tz,
        'server_time': datetime.now().isoformat(),
        'jobs': jobs,
    }


def _pick_random_image(schedule_id, folder, max_scan=2000):
    """从允许目录里随机选一张普通文件。软链接不进入抽样，也不打开。"""
    def skip_dir(name):
        return name in _SYSTEM_EXCLUDED_DIRS or name.startswith('.')

    chosen = None
    count = 0
    try:
        candidates = iter_regular_files(_images_dir, folder, skip_dir=skip_dir)
        for rel in candidates:
            if os.path.splitext(rel)[1].lower() not in IMAGE_EXTENSIONS:
                continue
            count += 1
            if random.randint(1, count) == 1:
                chosen = rel
            if count >= max_scan:
                logger.info(
                    f'[schedule:{schedule_id}] scan stopped at {max_scan} files '
                    '(folder may contain more)'
                )
                return chosen
    except MissingPath:
        raise Exception(f'文件夹不存在: {folder}')
    except UnsafePath:
        raise Exception('非法路径')

    logger.info(f'[schedule:{schedule_id}] scanned {count} image(s)')
    return chosen


def _is_landscape_orientation(orientation):
    return orientation == 90


def _processing_size(device_width, device_height, orientation):
    """横屏相框：先按逻辑横屏尺寸处理，再旋转回物理分辨率。"""
    if not device_width or not device_height:
        return None, None, 0
    if _is_landscape_orientation(orientation):
        return device_height, device_width, orientation
    return device_width, device_height, 0


def _rotate_to_device(img, orientation):
    """将逻辑横屏画面顺时针旋转 90° 为设备物理像素方向。"""
    if _is_landscape_orientation(orientation):
        return img.transpose(Image.ROTATE_270)
    return img


def _apply_blur_fill(img, device_width, device_height):
    """毛玻璃填充：以模糊放大的原图为背景，居中叠加适应缩放的原图。"""
    # 背景：等比例放大裁切至目标尺寸，再做高斯模糊
    bg = ImageOps.fit(img.copy(), (device_width, device_height), Image.LANCZOS)
    bg = bg.filter(ImageFilter.GaussianBlur(radius=24))
    # 前景：等比例缩放至恰好放入目标尺寸（保持原始比例）
    fg = img.copy()
    fg.thumbnail((device_width, device_height), Image.LANCZOS)
    offset = ((device_width - fg.width) // 2, (device_height - fg.height) // 2)
    bg.paste(fg, offset)
    return bg


def execute_schedule(schedule_id):
    from database import get_schedule, get_account, update_schedule_run_status, update_account_token
    from api_client import InkJoyClient

    logger.info(f'[schedule:{schedule_id}] START execute at {datetime.now().isoformat()}')

    schedule = get_schedule(schedule_id)
    if not schedule:
        logger.warning(f'[schedule:{schedule_id}] not found in DB, skip')
        return
    if not schedule['enabled']:
        logger.warning(f'[schedule:{schedule_id}] disabled, skip')
        return

    account = get_account(schedule['account_id'])
    if not account:
        update_schedule_run_status(schedule_id, 'error', f'关联账号不存在 (account_id={schedule["account_id"]})')
        logger.error(f'[schedule:{schedule_id}] FAILED: 关联账号不存在')
        return

    lock = _email_locks[account['id']]
    if not lock.acquire(blocking=False):
        logger.info(f'[schedule:{schedule_id}] waiting for account {account["id"]} lock…')
        lock.acquire()

    try:
        logger.info(f'[schedule:{schedule_id}] logging in for account {account["id"]}')
        client = InkJoyClient(account['server_url'])

        login_data = None
        for _attempt in range(3):
            try:
                login_data = client.login(account['email'], account['password'])
                break
            except Exception as _e:
                if _attempt < 2:
                    from transport_crypto import redact_text
                    logger.warning(
                        f'[schedule:{schedule_id}] login attempt {_attempt + 1} failed: {redact_text(_e)}, retrying in 5s…'
                    )
                    time.sleep(5)
                else:
                    raise

        update_account_token(account['id'], login_data['token'])
        logger.info(f'[schedule:{schedule_id}] login OK')

        device_orientation = schedule.get('device_orientation') or 0
        try:
            for dev in client.get_devices():
                if dev.get('deviceId') == schedule['device_id']:
                    device_orientation = dev.get('orientation') or device_orientation
                    break
        except Exception as _e:
            logger.warning(f'[schedule:{schedule_id}] could not refresh device orientation: {_e}')

        image_rel = _pick_random_image(schedule_id, schedule['folder_path'])
        if not image_rel:
            raise Exception(f'文件夹（含子文件夹）中没有图片: {schedule["folder_path"]}')
        logger.info(f'[schedule:{schedule_id}] selected: {image_rel}')

        device_width = schedule.get('device_width')
        device_height = schedule.get('device_height')
        resize_mode = schedule.get('resize_mode', 'crop')
        isfr_adjust = {
            'isfr_auto': 'AUTO',
            'isfr_fill': 'FILL',
            'isfr_crop': 'CROP',
        }.get(resize_mode)

        if isfr_adjust:
            # ISFR 由云端按相框分辨率排版，这里只转正并编码原图
            try:
                fd = open_regular(_images_dir, image_rel)
            except UnsafePath:
                raise Exception('非法路径')
            except MissingPath:
                raise Exception('文件不存在')
            with os.fdopen(fd, 'rb') as fh:
                image_data, ext, _ = encode_image_for_publish(fh, os.path.splitext(image_rel)[1])
            logger.info(
                f'[schedule:{schedule_id}] ISFR {isfr_adjust} original encoded as {ext}, '
                f'size={len(image_data)} bytes'
            )
        else:
            try:
                fd = open_regular(_images_dir, image_rel)
            except UnsafePath:
                raise Exception('非法路径')
            except MissingPath:
                raise Exception('文件不存在')
            with os.fdopen(fd, 'rb') as fh:
                # open_image 已按 EXIF 转正；这里的尺寸是观看方向，后面再适配相框
                img = ensure_rgb(open_image(fh, os.path.splitext(image_rel)[1]))
            proc_w, proc_h, orient = _processing_size(device_width, device_height, device_orientation)

            if proc_w and proc_h:
                logger.info(
                    f'[schedule:{schedule_id}] resize {img.size} → {proc_w}×{proc_h} '
                    f'(orient={device_orientation}) mode={resize_mode}'
                )

                if resize_mode == 'crop':
                    img = ImageOps.fit(img, (proc_w, proc_h), Image.LANCZOS)
                elif resize_mode == 'blur':
                    img = _apply_blur_fill(img, proc_w, proc_h)
                else:
                    img = img.resize((proc_w, proc_h), Image.LANCZOS)

                img = _rotate_to_device(img, orient)

            output = BytesIO()
            ext, mimetype = save_for_display(img, output)
            output.seek(0)
            image_data = output.read()
            logger.info(f'[schedule:{schedule_id}] image encoded as {ext}, size={len(image_data)} bytes')

        logger.info(f'[schedule:{schedule_id}] publishing')
        client.publish_image(
            schedule['device_id'], image_data, filename=f'image.{ext}',
            adjust=isfr_adjust, timezone=_tz,
        )
        update_schedule_run_status(schedule_id, 'success')
        logger.info(f'[schedule:{schedule_id}] DONE OK')

    except Exception as e:
        from transport_crypto import redact_text
        logger.error(f'[schedule:{schedule_id}] FAILED: {redact_text(e)}')
        update_schedule_run_status(schedule_id, 'error', redact_text(e))

    finally:
        lock.release()
