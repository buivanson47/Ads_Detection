Yêu cầu hệ thống: linux
Thư viện cho luồng stream: ffmpeg, tsduck,
Thư viện cho nhận diện ảnh: opencv-python-headless, numpy, python 3.11
Folder images có đủ các ảnh hình hiệu và file jason quy định thời gian quảng cáo durations.json: 
{
  "1.jpg": 60,
  "2.jpg": 120
}
Các bước triển khai: 
Cấp quyền:
chmod +x run_scte35.sh restreamer.sh
sudo mkdir -p /spool/scte35
sudo chown -R $USER:$USER /spool/scte35
Chạy chương trình:
./run_scte35.sh
