import cv2
import sys
import json
import os
import numpy as np

current_polygon = []
frame_copy = None
original_frame = None

def redraw_state(width, height):
    """Redraw the original frame with the currently drawing polygon."""
    global frame_copy, original_frame, current_polygon
    if original_frame is None:
        return
    frame_copy = original_frame.copy()
    
    # Draw current polygon points and lines (in green)
    for i, pt in enumerate(current_polygon):
        cv2.circle(frame_copy, pt, 5, (0, 255, 0), -1)
        if i > 0:
            cv2.line(frame_copy, current_polygon[i-1], current_polygon[i], (0, 255, 0), 2)

def mouse_callback(event, x, y, flags, param):
    global current_polygon, frame_copy
    if event == cv2.EVENT_LBUTTONDOWN:
        current_polygon.append((x, y))
        width, height = param['width'], param['height']
        redraw_state(width, height)
        cv2.imshow("Zone Mapper", frame_copy)

def main():
    global current_polygon, frame_copy, original_frame
    
    cameras_file = os.path.join("data", "cameras.json")
    if not os.path.exists(cameras_file):
        print(f"❌ Error: {cameras_file} not found.")
        print("Please ensure you have generated cameras.json first.")
        sys.exit(1)
        
    with open(cameras_file, "r") as f:
        cam_map = json.load(f)

    print("\n--- 🛠️ CV Zone Calibration Tool (Multi-Camera) ---")
    print("INSTRUCTIONS:")
    print(" - Click left mouse button to draw polygon points.")
    print(" - Press 'c' to CONFIRM the completed polygon and move to next camera.")
    print(" - Press 's' to SKIP drawing a polygon for the current camera.")
    print(" - Press 'r' to RESET the current polygon if you made a mistake.")
    print(" - Press 'q' to QUIT without saving any further progress.")
    print("--------------------------------------------------\n")

    for cam_id, config in cam_map.items():
        source = config.get("source")
        zone_name = config.get("zone_name", "unknown")
        
        if not source or not os.path.exists(source):
            print(f"⚠️ Warning: Cannot find video source '{source}' for {cam_id}. Skipping.")
            continue
            
        print(f"\n📍 Mapping Camera: {cam_id} | Zone: {zone_name} | Source: {source}")
        
        cap = cv2.VideoCapture(source)
        ret, frame = cap.read()
        cap.release()

        if not ret or frame is None:
            print(f"❌ Error: Could not read {source}. Skipping.")
            continue

        height, width = frame.shape[:2]
        original_frame = frame.copy()
        frame_copy = frame.copy()
        current_polygon = []

        cv2.namedWindow("Zone Mapper", cv2.WINDOW_NORMAL)
        cv2.resizeWindow("Zone Mapper", width, height)
        cv2.setMouseCallback("Zone Mapper", mouse_callback, param={'width': width, 'height': height})

        mapped = False
        while not mapped:
            display_frame = frame_copy.copy()
            
            # Add HUD
            cv2.putText(display_frame, f"Cam: {cam_id} | Zone: {zone_name}", (20, 40), 
                        cv2.FONT_HERSHEY_SIMPLEX, 1, (0, 255, 255), 2, cv2.LINE_AA)
            
            instructions = "Click points | 'c': confirm | 's': skip | 'r': reset | 'q': quit"
            cv2.putText(display_frame, instructions, (20, height - 30), 
                        cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2, cv2.LINE_AA)
            
            cv2.imshow("Zone Mapper", display_frame)
            key = cv2.waitKey(10) & 0xFF

            if key == ord('c'):
                if len(current_polygon) < 3:
                    print("⚠️ A polygon requires at least 3 points. Please click more points.")
                    continue
                
                # Close the polygon visually
                cv2.line(frame_copy, current_polygon[-1], current_polygon[0], (0, 255, 0), 2)
                cv2.imshow("Zone Mapper", frame_copy)
                cv2.waitKey(300)

                # Convert to normalized coordinates (0.0 -> 1.0)
                normalized_poly = [[round(x / width, 4), round(y / height, 4)] for x, y in current_polygon]
                config["detection_polygon"] = normalized_poly

                print(f"✅ Saved polygon for '{cam_id}' -> {normalized_poly}")
                mapped = True
                
            elif key == ord('s'):
                print(f"⏭️ Skipped mapping for '{cam_id}'.")
                mapped = True
                
            elif key == ord('r'):
                print("🔄 Resetting current polygon points.")
                current_polygon = []
                redraw_state(width, height)

            elif key == ord('q'):
                print("🛑 Quit requested. Saving progress so far and exiting.")
                mapped = True
                cv2.destroyAllWindows()
                # break outer loop
                with open(cameras_file, "w") as f:
                    json.dump(cam_map, f, indent=4)
                sys.exit(0)

    cv2.destroyAllWindows()

    # Save to data/cameras.json
    with open(cameras_file, "w") as f:
        json.dump(cam_map, f, indent=4)
    
    print(f"\n🎉 All mapping complete! Saved to {cameras_file}.")

if __name__ == "__main__":
    main()
