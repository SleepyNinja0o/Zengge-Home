# Zengge Mesh Component for Home Assistant
![alt text](https://github.com/SleepyNinja0o/Zengge-Home/blob/main/images/icon.png)<br/>
<br/>
Control your Zengge bluetooth mesh lights from Home Assistant!

## Requirements

- Home Assistant **2026.8** or newer (**2026.11** or newer to install through Marketplace)
- A Bluetooth adapter set up in Home Assistant (the built-in **Bluetooth** integration)
- At least one Zengge light in Bluetooth range of that adapter
- Your **Hao Deng** app account (used once, to import your lights)

## Recommendations
- Setup an ESPHome Bluetooth Proxy close to your Zengge lights, they do not get good distance over bluetooth.

## Install with Marketplace (recommended)

1. In Home Assistant go to **Settings** → **Marketplace**
1. Add this repository as a custom repository:
   1. Click the **⋮** menu (top right) and choose **Custom repositories**
   1. Repository: `https://github.com/SleepyNinja0o/Zengge-Home`
   1. Type: **Integration**
   1. Click **Add**
1. Search Marketplace for **Zengge Mesh**, open it and click **Download**
1. Restart Home Assistant
1. Continue with [Setup](#setup) below

## Install manually

1. In your Home Assistant config folder (the one containing `configuration.yaml`), create a `custom_components` folder if it doesn't exist yet.
1. Copy the `custom_components/zenggemesh` folder from this repository into it, so you end up with `custom_components/zenggemesh/manifest.json`.
1. Restart Home Assistant
1. Continue with [Setup](#setup) below

With SSH access (for example the **Advanced SSH & Web Terminal** add-on), you can copy the folder from your computer in one step, run from the root of this repository:

```
scp -r custom_components/zenggemesh root@homeassistant.local:/config/custom_components/
```

Replace `homeassistant.local` with your Home Assistant's address if needed. Run the same command again to update, then restart Home Assistant.

## Setup
1. In Home Assistant click on `Settings`
1. Click on `Devices & services`
1. Click on `+ Add integration`
1. Search for and select `Zengge Mesh`
1. Enter you `username` and `password` you also use in the **Hao Deng** app
1. The system will download you light list and add them to Home Assistant
1. Once the system could connect to one of the lights your lights will show up as _available_ and can be controlled from HA   
1. Enjoy :)

## Troubleshooting
**As of right now, only the first place is retrieved from the Hao Deng servers, currently working on this**<br/><br/>
**Make sure that at least *1 device/light* is in *bluetooth range* of your Home Assistant server.**

If you run into issues during setup or controlling the lights please increase logging and provide them when creating an issue:

Add `custom_components.zenggemesh: debug` to the `logger` config in you `configuration.yaml`:

```yaml
logger:
  default: error
  logs:
     custom_components.zenggemesh: debug
```
Restart Home Assistant for logging to begin.<br/>
Logs can be found under Settings - System - Logs - Home Assistant Core<br/>
Be sure to click **Load Full Logs** in order to retrieve all logs.<br/>

## Credits
The majority of this work was based on the [home-assistant-awox](https://github.com/fsaris/home-assistant-awox) integration created by **@fsaris** .<br/>
Huge shotout to him for all his hard work!<br/><br/>

Also, many kudos to **@donparlor** and **@cocoto** for their continued support on this project!<br/>It is appreciated very much!
