import os

# 服务器配置
SERVER_HOST = "0.0.0.0"  # 服务器监听地址
SERVER_PORT = 3000  # 服务器端口
SERVER_URL = "https://forward-msg.example.com"  # 对外服务地址，可根据实际部署环境修改
DEBUG = False  # 调试模式
THREADED = True  # 多线程支持

# 文件路径配置
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_FOLDER = os.path.join(BASE_DIR, 'uploads')
IMAGE_FOLDER = os.path.join(UPLOAD_FOLDER, 'images')
DATA_FOLDER = os.path.join(UPLOAD_FOLDER, 'data')
IMAGE_INDEX_FILE = os.path.join(UPLOAD_FOLDER, 'image_index.json')
MAPPING_FILE = os.path.join(UPLOAD_FOLDER, 'id_mapping.json')

# 图片下载配置
IMAGE_DOWNLOAD_TIMEOUT = 30  # 图片下载超时时间（秒）
IMAGE_DOWNLOAD_WORKERS = 4  # 每个服务进程的固定后台下载 worker 数量
CDN_CACHE_MAX_AGE = 31536000  # Cloudflare 等共享 CDN 的边缘缓存时间（秒）

# 日志配置
LOG_LEVEL = "DEBUG"  # 日志级别
LOG_FORMAT = '%(asctime)s - %(name)s - %(levelname)s - %(message)s'

# QQ头像配置，但是由于QQ限制，大部分情况下并不能加载出头像
QQ_AVATAR_URL_TEMPLATE = "http://q1.qlogo.cn/g?b=qq&nk={user_id}&s=640"

# CORS配置
ENABLE_CORS = True
