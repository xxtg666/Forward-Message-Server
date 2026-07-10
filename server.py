#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import uuid
import json
import httpx
import datetime
import threading
import logging
import queue
from copy import deepcopy
from flask import Flask, request, jsonify, send_file, abort
from flask_cors import CORS
from werkzeug.utils import secure_filename

# 导入配置
from config import *

# 配置日志
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL),
    format=LOG_FORMAT,
    handlers=[
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

app = Flask(__name__)

# 启用CORS，允许所有域的跨域请求
if ENABLE_CORS:
    CORS(app, send_wildcard=True)

# 确保目录存在
os.makedirs(IMAGE_FOLDER, exist_ok=True)
os.makedirs(DATA_FOLDER, exist_ok=True)

# 使用应用级无界队列解耦上传请求和图片网络下载。
image_download_queue = queue.Queue()
image_index_lock = threading.Lock()
download_workers_lock = threading.Lock()
download_workers = []


def set_public_cache(response):
    """为浏览器和 Cloudflare 等共享 CDN 设置公开持久缓存策略。"""
    response.headers['Cache-Control'] = 'public, immutable'
    cdn_cache_control = (
        f'public, max-age={CDN_CACHE_MAX_AGE}, immutable'
    )
    response.headers['CDN-Cache-Control'] = cdn_cache_control
    response.headers['Cloudflare-CDN-Cache-Control'] = cdn_cache_control
    return response


def enqueue_tasks_after_response(response, tasks):
    """注册严格执行一次的响应关闭回调，避免重复 close 导致重复下载。"""
    queued_tasks = tuple(tasks)
    callback_lock = threading.Lock()
    callback_finished = False

    def enqueue_once():
        nonlocal callback_finished
        with callback_lock:
            if callback_finished:
                return
            callback_finished = True
        enqueue_download_tasks(queued_tasks)

    response.call_on_close(enqueue_once)


def process_message_items(items, download_tasks):
    """
    递归处理消息段。

    图片会被替换为本站地址并加入下载队列；合并转发消息中的节点会继续
    递归处理，从而保证任意嵌套层级的图片都不会把上游临时 URL 暴露给前端。
    """
    if not isinstance(items, list):
        return []

    processed_items = []
    for item in items:
        if not isinstance(item, dict):
            processed_items.append(deepcopy(item))
            continue

        item_type = item.get('type')
        item_data = item.get('data')

        # 转发节点可能包含很大的后代树，先深拷贝再递归会反复复制整棵子树。
        if item_type == 'forward' and isinstance(item_data, dict):
            processed_item = dict(item)
            processed_item['data'] = dict(item_data)
        else:
            processed_item = deepcopy(item)

        if item_type == 'image' and isinstance(item_data, dict):
            image_url = item_data.get('url', '')
            if image_url:
                image_uuid = str(uuid.uuid4())
                processed_item['data']['url'] = f"{SERVER_URL}/image/{image_uuid}"
                download_tasks.append((image_url, image_uuid))
        elif item_type == 'forward' and isinstance(item_data, dict):
            content = item_data.get('content')
            if isinstance(content, list):
                processed_item['data']['content'] = [
                    process_forward_message(node, download_tasks)
                    for node in content
                ]

        processed_items.append(processed_item)

    return processed_items


def format_chat_message(message, download_tasks):
    """将任意层级的消息节点统一格式化为前端使用的聊天消息结构。"""
    sender = message.get('sender')
    if not isinstance(sender, dict):
        sender = {}

    user_id = sender.get('user_id', message.get('user_id', ''))
    nickname = sender.get('nickname') or message.get('nickname') or '未知用户'
    avatar = message.get('avatar') or QQ_AVATAR_URL_TEMPLATE.format(
        user_id=user_id
    )

    message_items = message.get('message')
    if not isinstance(message_items, list):
        message_items = message.get('content')
    if not isinstance(message_items, list):
        message_items = []

    timestamp = message.get('time', message.get('timestamp', 0))
    message_id = message.get('message_id', message.get('id', ''))

    return {
        'id': str(message_id),
        'nickname': nickname,
        'avatar': avatar,
        'message': process_message_items(message_items, download_tasks),
        'timestamp': format_timestamp(timestamp),
    }


def process_forward_message(message, download_tasks):
    """使用与最外层相同的规则格式化合并转发中的单个节点。"""
    if not isinstance(message, dict):
        return deepcopy(message)

    # 少数实现会直接把消息段放进 content，而不是再包一层节点。
    if (
        'type' in message
        and 'data' in message
        and 'message' not in message
        and 'content' not in message
    ):
        return process_message_items([message], download_tasks)[0]

    return format_chat_message(message, download_tasks)


def make_image_urls_absolute(value):
    """递归补全所有层级的本站图片 URL，兼容历史保存的相对地址。"""
    if isinstance(value, list):
        for item in value:
            make_image_urls_absolute(item)
        return

    if not isinstance(value, dict):
        return

    data = value.get('data')
    if value.get('type') == 'image' and isinstance(data, dict):
        url = data.get('url')
        if isinstance(url, str) and url.startswith('/'):
            data['url'] = f"{SERVER_URL}{url}"

    for child in value.values():
        make_image_urls_absolute(child)

@app.route('/', methods=['GET'])
def index():
    """
    返回主页面
    """
    logger.debug("请求主页面")
    try:
        response = send_file(
            'index.html',
            conditional=True,
            etag=True,
        )
        return set_public_cache(response)
    except Exception as e:
        logger.error(f"返回主页面失败: {str(e)}", exc_info=True)
        return jsonify({"status": "error", "message": "Page not found"}), 404

@app.route('/upload/<ori_id>', methods=['POST'])
def upload_chat_data(ori_id):
    """
    上传合并转发消息的接口
    接收格式参考 upload_data.json
    """
    logger.info(f"接收到上传请求 - 入口点，原始ID: {ori_id}")
    try:
        # 获取上传的JSON数据
        logger.debug("尝试获取JSON数据")
        upload_data = request.get_json(force=True, silent=True)
        if upload_data is None:
            logger.error("无法解析JSON数据")
            return jsonify({"status": "error", "message": "Invalid JSON data"}), 400
            
        logger.debug(f"接收到的数据大小: {len(str(upload_data)) if upload_data else 0} 字节")
        
        if not upload_data or 'data' not in upload_data or 'messages' not in upload_data['data']:
            logger.error("无效的数据格式")
            return jsonify({"status": "error", "message": "Invalid data format"}), 400
        
        # 生成UUID作为此次合并转发消息的唯一标识
        chat_uuid = str(uuid.uuid4())
        logger.info(f"生成聊天UUID: {chat_uuid}")
        
        # 保存原始ID与UUID的映射关系
        save_id_mapping(ori_id, chat_uuid)
        logger.info(f"保存ID映射: {ori_id} -> {chat_uuid}")
        
        # 处理消息数据、重写本地图片 URL，并收集后台下载任务
        processed_messages = []
        download_tasks = []  # 存储异步下载任务
        
        logger.info(f"开始处理 {len(upload_data['data']['messages'])} 条消息")
        for msg_idx, msg in enumerate(upload_data['data']['messages']):
            logger.debug(f"处理消息 {msg_idx+1}/{len(upload_data['data']['messages'])}")
            # 使用message列表而不是raw_message
            if 'message' not in msg:
                logger.warning("消息中没有message字段，跳过")
                continue
                
            user_id = msg.get('sender', {}).get('user_id', '')
            logger.debug(f"处理用户ID: {user_id}")

            # 顶层和所有嵌套节点共用同一套格式化规则。
            logger.debug(f"处理消息内容，共 {len(msg['message'])} 个元素")
            processed_messages.append(
                format_chat_message(msg, download_tasks)
            )
        
        # 将处理后的数据保存到文件
        logger.info(f"保存处理后的数据到文件: {chat_uuid}.json")
        json_path = os.path.join(DATA_FOLDER, f"{chat_uuid}.json")
        with open(json_path, 'w', encoding='utf-8') as f:
            json.dump(processed_messages, f, ensure_ascii=False, indent=2)
        logger.debug(f"文件保存成功: {json_path}")
        
        response = jsonify({
            "status": "success",
            "chat_uuid": chat_uuid,
            "message": "Chat data uploaded and processed successfully",
            "chat_data_url": f"{SERVER_URL}/chat-data/{chat_uuid}.json"
        })

        # WSGI 完成响应发送后才入队，图片网络请求不进入上传请求生命周期。
        if download_tasks:
            enqueue_tasks_after_response(response, download_tasks)

        logger.info(
            f"上传处理完成，立即返回响应；发送后入队图片任务: "
            f"{len(download_tasks)}"
        )
        return response
        
    except Exception as e:
        logger.error(f"上传处理异常: {str(e)}", exc_info=True)
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/mapping/<ori_id>', methods=['GET'])
def get_mapping(ori_id):
    """
    根据原始ID获取聊天记录ID的接口
    """
    logger.debug(f"请求ID映射: {ori_id}")
    
    # 从文件中读取映射关系
    mapping = load_id_mapping()
    
    if ori_id in mapping:
        chat_uuid = mapping[ori_id]
        logger.debug(f"找到ID映射: {ori_id} -> {chat_uuid}")
        response = jsonify({
            "status": "success",
            "ori_id": ori_id,
            "chat_uuid": chat_uuid,
            "chat_data_url": f"{SERVER_URL}/chat-data/{chat_uuid}.json"
        })
        set_public_cache(response)
        response.add_etag()
        return response.make_conditional(request)
    else:
        logger.warning(f"未找到ID映射: {ori_id}")
        return jsonify({"status": "error", "message": "Mapping not found"}), 404

def image_download_worker(worker_number):
    """持续消费图片下载队列；单个任务失败不会终止 worker。"""
    logger.info(f"图片下载 worker {worker_number} 已启动")
    with httpx.Client() as client:
        while True:
            image_url, image_uuid = image_download_queue.get()
            try:
                download_image(image_url, image_uuid, client=client)
            except Exception as e:
                logger.error(
                    f"图片下载 worker {worker_number} 处理任务失败: "
                    f"{image_uuid}, 错误: {str(e)}",
                    exc_info=True,
                )
            finally:
                image_download_queue.task_done()


def ensure_download_workers_started():
    """确保当前进程拥有配置数量的后台 worker。"""
    with download_workers_lock:
        alive_workers = [worker for worker in download_workers if worker.is_alive()]
        download_workers[:] = alive_workers
        worker_count = max(1, int(IMAGE_DOWNLOAD_WORKERS))
        for worker_number in range(len(alive_workers) + 1, worker_count + 1):
            worker = threading.Thread(
                target=image_download_worker,
                args=(worker_number,),
                name=f"image-download-{worker_number}",
                daemon=True,
            )
            worker.start()
            download_workers.append(worker)


def enqueue_download_tasks(tasks):
    """将图片任务快速放入无界内存队列，不执行任何网络请求。"""
    ensure_download_workers_started()
    for task in tasks:
        image_download_queue.put_nowait(task)
    logger.info(
        f"已加入 {len(tasks)} 个图片下载任务，当前队列长度: "
        f"{image_download_queue.qsize()}"
    )


@app.route('/image/<image_uuid>', methods=['GET'])
def get_image(image_uuid):
    """
    获取图片的接口
    """
    logger.debug(f"请求图片: {image_uuid}")

    # 从文件中查找图片路径
    image_path = find_image_path(image_uuid)

    if not image_path or not os.path.exists(image_path):
        logger.warning(f"图片未找到: {image_uuid}，返回404")
        abort(404)  # 直接返回404状态码

    logger.debug(f"返回图片: {image_uuid}")
    response = send_file(
        image_path,
        conditional=True,
        etag=True,
    )
    return set_public_cache(response)


@app.route('/chat-data/<chat_uuid>', methods=['GET'])
@app.route('/chat-data/<chat_uuid>.json', methods=['GET'])
def get_chat_data(chat_uuid):
    """
    获取合并转发消息的接口
    返回格式参考 chat_data.json
    """
    logger.debug(f"请求聊天数据: {chat_uuid}")

    # 从文件中加载聊天数据
    file_path = os.path.join(DATA_FOLDER, f"{chat_uuid}.json")
    if not os.path.exists(file_path):
        logger.warning(f"聊天数据未找到: {chat_uuid}")
        return jsonify({"status": "error", "message": "Chat data not found"}), 404

    try:
        logger.debug(f"从文件加载聊天数据: {file_path}")
        with open(file_path, 'r', encoding='utf-8') as f:
            chat_data = json.load(f)

        # 确保所有层级的图片 URL 都是完整的服务器 URL
        make_image_urls_absolute(chat_data)
    except Exception as e:
        logger.error(f"加载聊天数据失败: {str(e)}", exc_info=True)
        return jsonify({"status": "error", "message": str(e)}), 500

    # 设置响应头，确保JavaScript可以正确读取
    logger.debug(f"返回聊天数据: {chat_uuid}")
    response = app.response_class(
        response=json.dumps(chat_data, ensure_ascii=False),
        status=200,
        mimetype='application/json'
    )
    set_public_cache(response)
    response.add_etag()
    # CORS头部已由flask-cors自动添加
    return response.make_conditional(request)


def download_image(url, image_uuid, client=None):
    """
    下载图片并保存到本地，添加超时保护，使用 httpx。
    传入 client 时复用 worker 的连接池。
    """

    if client is None:
        with httpx.Client() as owned_client:
            return download_image(url, image_uuid, client=owned_client)

    try:
        response = client.get(url, timeout=IMAGE_DOWNLOAD_TIMEOUT)
        response.raise_for_status()  # 检查响应状态，非 200 会抛出异常

        # 从内容类型确定文件扩展名
        content_type = response.headers.get('Content-Type', '')
        if 'jpeg' in content_type or 'jpg' in content_type:
            ext = 'jpg'
        elif 'png' in content_type:
            ext = 'png'
        elif 'gif' in content_type:
            ext = 'gif'
        elif 'webp' in content_type:
            ext = 'webp'
        else:
            ext = 'jpg'

        # 保存图片
        image_filename = f"{image_uuid}.{ext}"
        image_path = os.path.join(IMAGE_FOLDER, image_filename)

        with open(image_path, 'wb') as f:
            f.write(response.content)  # 直接写入响应内容

        # 更新图片索引文件
        save_image_index(image_uuid, image_path)
        logger.debug(f"图片下载成功: {image_uuid}")

    except httpx.TimeoutException:
        logger.warning(f"图片下载超时: {image_uuid}")
    except httpx.HTTPStatusError as e:
        logger.warning(f"图片下载失败，状态码: {e.response.status_code}")
    except httpx.RequestError as e:
        logger.error(f"图片下载请求异常: {str(e)}")
    except Exception as e:
        logger.error(f"图片下载异常: {str(e)}", exc_info=True)


def save_image_index(image_uuid, image_path):
    """
    保存图片UUID和路径的映射到文件
    """
    try:
        # 多个下载 worker 可能同时完成，索引的读改写必须串行执行。
        with image_index_lock:
            image_index = {}
            if os.path.exists(IMAGE_INDEX_FILE):
                with open(IMAGE_INDEX_FILE, 'r', encoding='utf-8') as f:
                    try:
                        image_index = json.load(f)
                    except json.JSONDecodeError:
                        logger.warning("图片索引文件损坏，重新创建")
                        image_index = {}

            image_index[image_uuid] = image_path

            with open(IMAGE_INDEX_FILE, 'w', encoding='utf-8') as f:
                json.dump(image_index, f, ensure_ascii=False, indent=2)
            
        logger.debug(f"图片索引已更新: {image_uuid} -> {image_path}")
    except Exception as e:
        logger.error(f"保存图片索引失败: {str(e)}", exc_info=True)

def find_image_path(image_uuid):
    """
    从文件中查找图片路径
    """
    # 首先检查索引文件
    if os.path.exists(IMAGE_INDEX_FILE):
        try:
            with image_index_lock:
                with open(IMAGE_INDEX_FILE, 'r', encoding='utf-8') as f:
                    image_index = json.load(f)
                    if image_uuid in image_index:
                        return image_index[image_uuid]
        except Exception as e:
            logger.error(f"读取图片索引失败: {str(e)}", exc_info=True)
    
    # 如果索引中没有，尝试在目录中查找
    for ext in ['jpg', 'jpeg', 'png', 'gif', 'webp']:
        image_path = os.path.join(IMAGE_FOLDER, f"{image_uuid}.{ext}")
        if os.path.exists(image_path):
            # 找到后更新索引
            save_image_index(image_uuid, image_path)
            return image_path
    
    return None

def save_id_mapping(ori_id, chat_uuid):
    """
    保存原始ID与UUID的映射关系
    """
    try:
        # 读取现有映射
        mapping = load_id_mapping()
        
        # 更新映射
        mapping[ori_id] = chat_uuid
        
        # 写回文件
        with open(MAPPING_FILE, 'w', encoding='utf-8') as f:
            json.dump(mapping, f, ensure_ascii=False, indent=2)
            
        logger.debug(f"ID映射已更新: {ori_id} -> {chat_uuid}")
    except Exception as e:
        logger.error(f"保存ID映射失败: {str(e)}", exc_info=True)

def load_id_mapping():
    """
    加载原始ID与UUID的映射关系
    """
    mapping = {}
    if os.path.exists(MAPPING_FILE):
        try:
            with open(MAPPING_FILE, 'r', encoding='utf-8') as f:
                mapping = json.load(f)
        except json.JSONDecodeError:
            logger.warning("ID映射文件损坏，重新创建")
    return mapping

def format_timestamp(timestamp):
    """
    将Unix时间戳格式化为可读的日期时间字符串
    """
    try:
        if timestamp is None:
            return ''

        numeric_timestamp = timestamp
        if isinstance(timestamp, str):
            numeric_timestamp = float(timestamp.strip())

        # 兼容部分实现返回的毫秒级 Unix 时间戳。
        if abs(numeric_timestamp) >= 100_000_000_000:
            numeric_timestamp /= 1000

        dt = datetime.datetime.fromtimestamp(numeric_timestamp)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError, OverflowError):
        return str(timestamp)


# 应用启动时预先创建固定 worker；fork 后首次入队会再次检查并补齐当前进程的 worker。
ensure_download_workers_started()


if __name__ == '__main__':
    # 启动服务器
    logger.info(f"启动服务器，服务器地址: {SERVER_URL}")
    app.run(host=SERVER_HOST, port=SERVER_PORT, debug=DEBUG, threaded=THREADED)
