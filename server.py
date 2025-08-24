#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import uuid
import json
import httpx
import datetime
import threading
import logging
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
    CORS(app)

# 确保目录存在
os.makedirs(IMAGE_FOLDER, exist_ok=True)
os.makedirs(DATA_FOLDER, exist_ok=True)

@app.route('/', methods=['GET'])
def index():
    """
    返回主页面
    """
    logger.debug("请求主页面")
    try:
        return send_file('index.html')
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
        
        # 处理消息数据，下载图片并重写消息格式
        processed_messages = []
        download_tasks = []  # 存储异步下载任务
        
        logger.info(f"开始处理 {len(upload_data['data']['messages'])} 条消息")
        for msg_idx, msg in enumerate(upload_data['data']['messages']):
            logger.debug(f"处理消息 {msg_idx+1}/{len(upload_data['data']['messages'])}")
            # 使用message列表而不是raw_message
            if 'message' not in msg:
                logger.warning("消息中没有message字段，跳过")
                continue
                
            # 获取用户ID用于头像URL
            user_id = msg.get('sender', {}).get('user_id', '')
            logger.debug(f"处理用户ID: {user_id}")
            
            # 处理消息中的每个部分
            processed_msg = {
                'id': str(msg.get('message_id', '')),
                'nickname': msg.get('sender', {}).get('nickname', '未知用户'),
                'avatar': QQ_AVATAR_URL_TEMPLATE.format(user_id=user_id),  # 使用配置的QQ头像URL模板
                'message': [],
                'timestamp': format_timestamp(msg.get('time', 0))
            }
            
            # 处理消息内容
            logger.debug(f"处理消息内容，共 {len(msg['message'])} 个元素")
            for item_idx, item in enumerate(msg['message']):
                logger.debug(f"处理消息元素 {item_idx+1}/{len(msg['message'])}, 类型: {item.get('type', 'unknown')}")
                if item['type'] == 'image':
                    # 为图片生成UUID
                    image_uuid = str(uuid.uuid4())
                    image_url = item['data'].get('url', '')
                    logger.debug(f"发现图片，URL: {image_url[:30]}...")
                    
                    # 创建图片占位符，使用完整的服务器URL
                    processed_item = {
                        'type': 'image',
                        'data': {
                            'url': f"{SERVER_URL}/image/{image_uuid}"
                        }
                    }
                    processed_msg['message'].append(processed_item)
                    
                    # 添加异步下载任务
                    if image_url:
                        logger.debug(f"添加图片下载任务: {image_uuid}")
                        # 添加到下载队列
                        download_tasks.append((image_url, image_uuid))
                else:
                    # 直接添加其他类型的消息
                    processed_msg['message'].append(item)
            
            processed_messages.append(processed_msg)
        
        # 将处理后的数据保存到文件
        logger.info(f"保存处理后的数据到文件: {chat_uuid}.json")
        json_path = os.path.join(DATA_FOLDER, f"{chat_uuid}.json")
        with open(json_path, 'w', encoding='utf-8') as f:
            json.dump(processed_messages, f, ensure_ascii=False, indent=2)
        logger.debug(f"文件保存成功: {json_path}")
        
        # 启动后台线程处理所有下载任务
        if download_tasks:
            logger.info(f"启动后台线程处理 {len(download_tasks)} 个下载任务")
            bg_thread = threading.Thread(
                target=process_download_tasks,
                args=(download_tasks,),
                daemon=True
            )
            bg_thread.start()
            logger.debug("后台线程已启动")
        
        logger.info("上传处理完成，返回成功响应")
        return jsonify({
            "status": "success",
            "chat_uuid": chat_uuid,
            "message": "Chat data uploaded and processed successfully",
            "chat_data_url": f"{SERVER_URL}/chat-data/{chat_uuid}"
        })
        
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
        return jsonify({
            "status": "success",
            "ori_id": ori_id,
            "chat_uuid": chat_uuid,
            "chat_data_url": f"{SERVER_URL}/chat-data/{chat_uuid}"
        })
    else:
        logger.warning(f"未找到ID映射: {ori_id}")
        return jsonify({"status": "error", "message": "Mapping not found"}), 404

def process_download_tasks(tasks):
    """
    在后台线程中处理所有下载任务
    """
    logger.info(f"后台线程开始处理 {len(tasks)} 个下载任务")
    for image_url, image_uuid in tasks:
        try:
            logger.debug(f"开始下载图片: {image_uuid}")
            download_image(image_url, image_uuid)
            logger.debug(f"图片下载完成: {image_uuid}")
        except Exception as e:
            logger.error(f"图片下载失败: {image_uuid}, 错误: {str(e)}")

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
    return send_file(image_path)

@app.route('/chat-data/<chat_uuid>', methods=['GET'])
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
            
        # 确保所有图片URL都是完整的服务器URL
        for msg in chat_data:
            for item in msg.get('message', []):
                if item.get('type') == 'image' and 'url' in item.get('data', {}):
                    url = item['data']['url']
                    # 如果URL是相对路径，转换为绝对URL
                    if url.startswith('/'):
                        item['data']['url'] = f"{SERVER_URL}{url}"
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
    # CORS头部已由flask-cors自动添加
    return response

def download_image(url, image_uuid):
    """
    下载图片并保存到本地，添加超时保护，使用 httpx
    """

    try:
        # 使用 httpx 发起请求，设置超时
        with httpx.Client() as client:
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
        # 读取现有索引
        image_index = {}
        if os.path.exists(IMAGE_INDEX_FILE):
            with open(IMAGE_INDEX_FILE, 'r', encoding='utf-8') as f:
                try:
                    image_index = json.load(f)
                except json.JSONDecodeError:
                    logger.warning("图片索引文件损坏，重新创建")
                    image_index = {}
        
        # 更新索引
        image_index[image_uuid] = image_path
        
        # 写回文件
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
        dt = datetime.datetime.fromtimestamp(timestamp)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except:
        return str(timestamp)

if __name__ == '__main__':
    # 启动服务器
    logger.info(f"启动服务器，服务器地址: {SERVER_URL}")
    app.run(host=SERVER_HOST, port=SERVER_PORT, debug=DEBUG, threaded=THREADED)
