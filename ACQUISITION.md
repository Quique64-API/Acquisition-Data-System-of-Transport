# Transport acquisition software

ESP32-A sends motion, GPS and environmental measurements to the Raspberry Pi 4. ESP32-B captures SDP810 differential pressure. The Pi 4 logs telemetry and processes recorded sessions. The Pi 5 serves the camera stream.

| Directory | Contents |
| --- | --- |
| `firmware/` | Sensor sketches. Copy the ESP32-A configuration example to `secrets.h` before compiling. |
| `pi4/` | Watchdog TCP logger, session exporters and clock comparison tool. |
| `dashboard-v0441/` | v04.4.1 dashboard patch, processing modules, installation notes and pytest suite. |
| `pi5/` | MediaMTX configuration, camera service, installer and checks from the November 22 restore package. |

The dashboard patch relies on an existing recorder installation. See each package README before installing. This draft combines separately versioned components. The exact revision running on each device still needs confirmation.
