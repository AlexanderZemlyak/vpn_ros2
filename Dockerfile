FROM ros:humble-ros-base-jammy

ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    iproute2 \
    libgl1 \
    libglib2.0-0 \
    python3-numpy \
    python3-opencv \
    python3-pip \
    ros-humble-cv-bridge \
    ros-humble-demo-nodes-cpp \
    ros-humble-demo-nodes-py \
    ros-humble-rclpy \
    ros-humble-rmw-cyclonedds-cpp \
    ros-humble-sensor-msgs \
    ros-humble-std-msgs \
    && rm -rf /var/lib/apt/lists/*

# CPU-only PyTorch keeps the image suitable for hosts without a GPU.
RUN python3 -m pip install --no-cache-dir --upgrade pip \
    && python3 -m pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu \
        torch torchvision \
    && python3 -m pip install --no-cache-dir \
        "numpy<2" "opencv-python==4.10.0.84" "ultralytics>=8.3,<9"

# Bake the pretrained YOLO weights into the image so the listener works offline.
RUN mkdir -p /app/models \
    && cd /app/models \
    && python3 -c "from ultralytics import YOLO; YOLO('yolov8n.pt'); print('YOLO model downloaded')" \
    && test -s /app/models/yolov8n.pt

WORKDIR /app
COPY scripts/ /app/scripts/
RUN chmod +x /app/scripts/ros-entrypoint.sh
ENV PYTHONUNBUFFERED=1 \
    RMW_IMPLEMENTATION=rmw_cyclonedds_cpp \
    CYCLONEDDS_URI=file:///tmp/cyclonedds.xml \
    ROS_AUTOMATIC_DISCOVERY_RANGE=SYSTEM_DEFAULT \
    YOLO_MODEL=/app/models/yolov8n.pt
# Validate generated XML with the installed middleware, without needing a VPN.
RUN /bin/bash -c 'source /opt/ros/humble/setup.bash && python3 /app/scripts/check_dds.py'
ENTRYPOINT ["/app/scripts/ros-entrypoint.sh"]
