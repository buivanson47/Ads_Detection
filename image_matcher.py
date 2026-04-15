"""
image_matcher.py
Core component for real-time image recognition using a two-stage ORB/SIFT cascade.
"""

import cv2
import numpy as np
import os
import time


class ImageMatcher:
    def __init__(self, ref_folder, image_configs, orb_features=1000, sift_features=500):
        self.orb_detector = cv2.ORB_create(nfeatures=orb_features)
        self.orb_matcher = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True)
        
        self.sift_detector = cv2.SIFT_create(nfeatures=sift_features)
        index_params = dict(algorithm=1, trees=5)
        search_params = dict(checks=50)
        self.sift_matcher = cv2.FlannBasedMatcher(index_params, search_params)
        
        self.reference_images = self._load_reference_images(ref_folder, image_configs)
        
        self.ORB_HIGH_CONF_THRESH = 0.80
        self.ORB_LOW_CONF_THRESH = 0.40
        self.SIFT_CONF_THRESH = 0.60
        
    def _load_reference_images(self, ref_folder, image_configs, max_dim=800):
        reference_images = []
        
        for i, config in enumerate(image_configs):
            filename = config.get('filename')
            duration = config.get('duration', 0)
            
            if not filename:
                continue
                
            img_path = os.path.join(ref_folder, filename)
            if not os.path.exists(img_path):
                continue
                
            img = cv2.imread(img_path)
            if img is None:
                continue
            
            h, w = img.shape[:2]
            if max(h, w) > max_dim:
                scale = max_dim / max(h, w)
                img_color = cv2.resize(img, (int(w * scale), int(h * scale)))
            else:
                img_color = img.copy()
            
            gray = cv2.cvtColor(img_color, cv2.COLOR_BGR2GRAY)
            
            kp_orb, des_orb = self.orb_detector.detectAndCompute(gray, None)
            kp_sift, des_sift = self.sift_detector.detectAndCompute(gray, None)
            
            if des_orb is not None and des_sift is not None:
                reference_images.append({
                    'id': i,
                    'path': img_path,
                    'filename': filename,
                    'duration': duration,
                    'shape': img_color.shape[:2],
                    'orb_kp': kp_orb,
                    'orb_des': des_orb,
                    'sift_kp': kp_sift,
                    'sift_des': des_sift
                })
                
        return reference_images
    
    def match_frame(self, frame, processing_width=640):
        start_time = time.time()
        
        h, w = frame.shape[:2]
        ratio = h / w
        new_height = int(processing_width * ratio)
        
        frame_resized = cv2.resize(frame, (processing_width, new_height), interpolation=cv2.INTER_AREA)
        gray_frame = cv2.cvtColor(frame_resized, cv2.COLOR_BGR2GRAY)
        
        current_matches = []
        
        for ref_data in self.reference_images:
            is_orb_match, orb_geom_conf = self._match_frame_orb(gray_frame, ref_data)
            
            final_match = False
            final_conf = 0
            method_used = None
            
            if is_orb_match and orb_geom_conf >= self.ORB_HIGH_CONF_THRESH:
                final_match = True
                final_conf = orb_geom_conf
                method_used = 'orb'
            elif is_orb_match and orb_geom_conf >= self.ORB_LOW_CONF_THRESH:
                is_sift_match, sift_geom_conf = self._match_frame_sift(gray_frame, ref_data)
                if is_sift_match and sift_geom_conf >= self.SIFT_CONF_THRESH:
                    final_match = True
                    final_conf = sift_geom_conf
                    method_used = 'sift'
            
            if final_match:
                current_matches.append({
                    'id': ref_data['id'],
                    'confidence': final_conf,
                    'method': method_used,
                    'ref_data': ref_data
                })
        
        processing_time = time.time() - start_time
        
        if not current_matches:
            return {
                'matched': False, 'best_match_id': None, 'confidence': 0,
                'filename': None, 'duration': None, 'method': None, 'processing_time': processing_time
            }
        
        if len(current_matches) > 1:
            best_match = max(current_matches, key=lambda x: x['confidence'])
        else:
            best_match = current_matches[0]
            
        return {
            'matched': True,
            'best_match_id': best_match['id'],
            'confidence': best_match['confidence'],
            'filename': best_match['ref_data']['filename'],
            'duration': best_match['ref_data']['duration'],
            'method': best_match['method'],
            'processing_time': processing_time
        }
    
    def _match_frame_orb(self, gray_frame, ref_data):
        kp_frame, des_frame = self.orb_detector.detectAndCompute(gray_frame, None)
        return self._perform_match(
            des_frame, ref_data['orb_des'], kp_frame, ref_data['orb_kp'], 
            self.orb_matcher, False, 10, 0.7
        )
    
    def _match_frame_sift(self, gray_frame, ref_data, ratio_threshold=0.7):
        kp_frame, des_frame = self.sift_detector.detectAndCompute(gray_frame, None)
        return self._perform_match(
            des_frame, ref_data['sift_des'], kp_frame, ref_data['sift_kp'], 
            self.sift_matcher, True, 15, ratio_threshold
        )
    
    def _perform_match(self, frame_des, ref_des, frame_kp, ref_kp, matcher, is_flann, min_matches, ratio_threshold):
        if frame_des is None or len(frame_kp) < min_matches:
            return False, 0
        
        try:
            if is_flann:
                matches = matcher.knnMatch(ref_des, frame_des, k=2)
                good_matches = [m for m, n in matches if m.distance < ratio_threshold * n.distance]
            else:
                matches = matcher.match(ref_des, frame_des)
                good_matches = sorted(matches, key=lambda x: x.distance)[:int(len(matches) * 0.3)]
            
            if len(good_matches) >= min_matches:
                src_pts = np.float32([ref_kp[m.queryIdx].pt for m in good_matches]).reshape(-1, 1, 2)
                dst_pts = np.float32([frame_kp[m.trainIdx].pt for m in good_matches]).reshape(-1, 1, 2)
                
                homography, mask = cv2.findHomography(src_pts, dst_pts, cv2.RANSAC, 5.0)
                
                if homography is not None:
                    inliers = np.sum(mask)
                    geom_confidence = inliers / len(good_matches) if good_matches else 0
                    
                    if inliers >= min_matches and geom_confidence > 0.5:
                        return True, geom_confidence
                                
        except Exception:
            pass
            
        return False, 0
    
    def get_reference_info(self):
        return [
            {
                'id': ref['id'],
                'filename': ref['filename'],
                'path': ref['path'],
                'duration': ref['duration']
            }
            for ref in self.reference_images
        ]