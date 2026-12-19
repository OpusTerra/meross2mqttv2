#!/usr/local/bin/python3.9

import signal
import os
import paho.mqtt.client as mqtt
from meross_iot.manager import MerossManager
from meross_iot.http_api import MerossHttpClient
from meross_iot.model.enums import OnlineStatus, Namespace
import json
import asyncio
import argparse
import logging
import sys
from queue import Queue, Empty
from types import SimpleNamespace
from meross_iot.model.push.generic import GenericPushNotification
from meross_iot.controller.device import BaseDevice
from meross_iot.utilities.misc import current_version

# Denis Lambert - Janv 2021

# https://github.com/albertogeniola/MerossIot
# and extensively based on
# https://community.openhab.org/t/meross-python-library-with-mqtt/83362
# and
# https://gitlab.awesome-it.de/daniel.morlock/meross-bridge

_MODULE_VERSION = current_version()
_DEFAULT_UA_HEADER = f"MerossIOT/{_MODULE_VERSION}"


def getState(d, cNo=None):
    status = False

    if d.online_status == OnlineStatus.ONLINE:
        if cNo is None:
            status = d.is_on()
        else:
            status = d.is_on(cNo)

    if status:
        return "ON"
    return "OFF"


def getChannelName(d, cNo):
    return d.channels[cNo].name


def getJsonMsg(d, cNo=None):
    # {"state": "ON", "online": true, "type": "mss550x", "friendlyName": "perron jaune"}
    s = getChannelName(d, cNo)
    info = {"state": getState(d, cNo), "type": d.type, "ChannelName": s, "friendlyName": d.name,
            "online": d.online_status == OnlineStatus.ONLINE}

    return json.dumps(info)


class MerossOpenHabBridge:

    def __init__(self, args, log, loop):
        self.args = args

        self.log = log
        self.client = None
        self.meross_api = None
        self.manager = None
        self.loop = loop
        self.queue = Queue()
        self.stopped = False
        self.mqtt_auth = self.args.mqtt_usr is not None and self.args.mqtt_pswd is not None
        self.ua_header: str = _DEFAULT_UA_HEADER

    async def start(self):

        self.log.info("Starting Meross <> OpenHAB bridge task")

        self.log.info(f"MerossOpenHabBridge using {self.ua_header}")

        # self.client = mqtt.Client(self.args.mqtt_ident, clean_session=True)

        mqtt_password = self.args.mqtt_pswd or os.environ.get('OPENHAB_MQTT_PASSWORD')

        # paho-mqtt 2.0+ exige callback_api_version. VERSION2 = API courante (VERSION1 est deprecated).
        # Client ID different de mqtt_ident pour eviter un conflit avec un autre client (ex: Broker Thing OpenHAB)
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                  f"{self.args.mqtt_ident}-bridge", clean_session=True)

        # tous les callbacks AVANT connect
        self.client.on_connect = self.on_mqtt_connect
        self.client.on_disconnect = self.on_mqtt_disconnect
        self.client.on_message = self.handle_openhab_mqtt_message
        # loop_start() gere la reconnexion automatique, pas besoin de reconnect() manuel
        self.client.reconnect_delay_set(min_delay=1, max_delay=30)

        if self.mqtt_auth:
            self.client.username_pw_set(self.args.mqtt_usr, password=mqtt_password)

        lwm = "Meross Gone Offline"  # Last will message (doit etre defini AVANT will_set et AVANT connect)
        self.log.info(f'Setting Last will message "{lwm}" topic is {self.args.mqtt_ident}')
        self.client.will_set(self.args.mqtt_ident, lwm, qos=1, retain=False)

        # connect_async + loop_start: reessaie si le broker n'est pas encore disponible
        # Le publish {"state": True} est fait dans on_mqtt_connect (a chaque connexion/reconnexion)
        self.client.connect_async(self.args.mqtt_server, keepalive=60)
        self.client.loop_start()

        password = self.args.password or os.environ.get('MEROSS_PASSWORD')
        api_base = 'https://' + self.args.api_base_url

        # print(f"{api_base}  {self.args.email} {password}")

        try:
            self.meross_api = await MerossHttpClient.async_from_user_password(api_base_url=api_base,
                                                                              email=self.args.email, password=password)
        except Exception:
            self.log.exception("Meross login exception")
            print(f"Erreur de login - ajouter des apostrophes au besoin pour encapsuler le password")
            self.log.info(f"Erreur de login -- ajouter des apostrophes au besoin pour encapsuler le password")
            sys.exit(1)

        # voir https://githubmemory.com/repo/albertogeniola/MerossIot/issues/154
        self.manager = MerossManager(http_client=self.meross_api, over_limit_threshold_percentage=500)
        self.manager.register_push_notification_handler_coroutine(self.event_handler)

        await self.manager.async_init()

        # Discover devices.
        await self.manager.async_device_discovery()

        # subscribe to OpenHAB broker topic to control Meross Devices
        # as well as auto publish actual devices states
        await self.subscribe_broker()

    async def stop(self):
        self.stopped = True
        if self.client is not None:
            try:
                info = self.client.publish(self.args.mqtt_ident, payload=json.dumps({"state": False}), qos=0,
                                           retain=True)
                # attendre que le message parte avant de couper la connexion
                info.wait_for_publish(timeout=2)
            except Exception:
                self.log.exception("Could not publish offline state")
        if self.manager is not None:
            self.manager.unregister_push_notification_handler_coroutine(self.event_handler)
            self.manager.close()
        if self.meross_api is not None:
            await self.meross_api.async_logout()
        if self.client is not None:
            self.client.loop_stop()
            self.client.disconnect()

    # Appele par paho (dans son thread) a chaque connexion ET reconnexion au broker MQTT
    # Signature VERSION2: (client, userdata, flags, reason_code, properties)
    def on_mqtt_connect(self, client, userdata, flags, reason_code, properties):
        self.log.info(f"MQTT connected (reason_code={reason_code})")
        if reason_code.is_failure:
            return
        client.publish(self.args.mqtt_ident, payload=json.dumps({"state": True}), qos=0, retain=True)
        if self.manager is not None:
            # Avec clean_session=True les abonnements sont perdus a la reconnexion.
            # on_connect tourne dans le thread paho: on passe par la queue consommee par asyncio
            # qui va appeler subscribe_broker() (meme chemin que le message control/resub)
            self.queue.put_nowait((client, userdata, SimpleNamespace(
                topic=f"{self.args.mqtt_ident}/control", payload=b"resub", qos=0, retain=False)))

    # Signature VERSION2: (client, userdata, disconnect_flags, reason_code, properties)
    def on_mqtt_disconnect(self, client, userdata, disconnect_flags, reason_code, properties):
        if reason_code.is_failure:
            self.log.warning(
                f"Unexpected MQTT disconnect (reason_code={reason_code}), paho will auto re-connect")

    # internal loop waiting for messages published on OpenHAB MQTT
    async def consume(self):
        self.log.info("Starting consumer for OpenHAB MQTT messages ...")
        while not self.stopped:
            try:
                (client, userdata, message) = self.queue.get(block=False)
                await self.async_handle_openhab_mqtt_message(client, userdata, message)
            except Empty:
                await asyncio.sleep(0.1)
                continue

    # Message received from OpenHAB MQTT to be forwarded to a Meross devices (via MQTT)
    # Put in queue and consumed eventually by the queue loop above
    def handle_openhab_mqtt_message(self, client, userdata, message):
        self.queue.put_nowait((client, userdata, message))

    # General processing of the Message received from OpenHAB MQTT
    async def async_handle_openhab_mqtt_message(self, client, userdata, message):

        payload = str(message.payload.decode("utf-8"))
        self.log.info(
            f'Handling message from topic "{message.topic}": {payload}  with qos {message.qos} and retain flag {message.retain}')

        msg_split = message.topic.split("/")
        if len(msg_split) > 2:
            if msg_split[0] == self.args.mqtt_ident and msg_split[-1] == "set":
                await self.handle_message("/".join(msg_split[1:-1]), str(message.payload.decode("utf-8")))
        elif len(msg_split) > 1 and msg_split[0] == self.args.mqtt_ident and msg_split[1] == "control":
            self.log.info(
                "Receiving MQTT message '" + message.payload.decode("utf-8") + "' for Meross Bridge controlling")
            if message.payload.decode("utf-8") == "resub":
                await self.subscribe_broker()
            else:
                self.log.info("Nothing to do with '" + message.payload.decode("utf-8") + "'")

    # Device level processing of the Message received from OpenHAB MQTT

    async def handle_message(self, topic, messageStr):
        # print("topic %s -> handling message: %s" % (topic, messageStr))
        try:
            # si erreur dans le format du json recu
            msg = json.loads(messageStr)

            topic_split = topic.split("/")
            device_name = topic_split[0]

            if self.manager is not None:
                # find_devices retourne une liste (vide si rien trouve ou si l'appareil est hors ligne)
                devices = self.manager.find_devices(device_name=device_name, online_status=OnlineStatus.ONLINE)
                if not devices:
                    self.log.error("Device '%s' not found or offline !" % device_name)
                    return
                device = devices[0]

                if len(topic_split) == 1:
                    if 'state' in msg:
                        if msg['state'] == 'ON':
                            await device.async_turn_on(channel=0)
                        elif msg['state'] == 'OFF':
                            await device.async_turn_off(channel=0)
                    elif 'rgb' in msg:
                        # self.log.info(f'"For device {device.name} Will do rgb {msg['state']}"')
                        # On attend une chaîne "R,G,B" (ex: "255,0,0")
                        rgb_values = msg['rgb'].split(',')
                        if len(rgb_values) == 3:
                            r = int(rgb_values[0])
                            g = int(rgb_values[1])
                            b = int(rgb_values[2])

                            self.log.info(f"Setting device {device.name} to RGB: {r},{g},{b}")

                            # Appel à la librairie MerossIot
                            # Note: async_set_light_color prend souvent des tuples RGB
                            await device.async_set_light_color(rgb=(r, g, b), channel=0)
                        else:
                            self.log.error(f"Invalid RGB format received: {msg['rgb']}")

                elif len(topic_split) == 2:
                    channel_name = topic_split[1]
                    cNo = -1
                    if channel_name.startswith("channel_"):
                        cNo = int(channel_name.replace("channel_", ""))
                    else:
                        # MerossIot 0.4+: les canaux sont des objets avec .name
                        # (ancien code: channels[i]['devName'] == channel_name)
                        for i, ch in enumerate(device.channels):
                            if ch.name == channel_name:
                                cNo = i
                    if cNo > -1:
                        if 'state' in msg:
                            if msg['state'] == 'ON':
                                await device.async_turn_on(channel=cNo)
                            elif msg['state'] == 'OFF':
                                await device.async_turn_off(channel=cNo)
                    else:
                        self.log.error("Channel '%s' not found for device '%s'!" % (topic_split[1], device_name))

        except json.decoder.JSONDecodeError:
            self.log.error("String %s could not be converted to JSON" % messageStr)
        except Exception:
            self.log.exception("Unexpected error in MQTT message handling")

    # setup topics to be listened to when OpenHAB wants to to send a command to a Meross Device
    # no channel device topic format is meross/device name/set
    # and channel device is meross/device name/channel_x/set
    # where the expected json message is
    # { "state" : "OFF"} or { "state" : "ON"}
    # samples topics: meross/color-bulb/set, meross/Smart Outdoor Plug 2/channel_1/set meross/couleur/set
    # Note: le prefixe "meross" est en fait self.args.mqtt_ident (--mqtt-ident)

    async def subscribe_broker(self):
        # print("All the supported devices I found:")
        all_devices = self.manager.find_devices()
        self.log.info("Subscribing to OpenHab MQTT:")
        prefix = self.args.mqtt_ident
        for d in all_devices:
            # un probleme avec un appareil (hub, capteur sans is_on(), timeout...) ne doit pas
            # empecher les autres appareils d'etre traites
            try:
                # next statement is mandadory
                # ERROR:Please invoke async_update() for this device (couleur) before accessing its state.
                # Failure to do so may result in inconsistent state.
                try:
                    await d.async_update()  # fetch the complete device state.
                except Exception:
                    self.log.error(f'async_update timeout for {d.name}')

                if len(d.channels) > 1:
                    channels = d.channels
                    for i in range(len(channels)):
                        self.client.subscribe("%s/%s/channel_%i/set" % (prefix, d.name, i))
                        # self.client.subscribe(f'{self.args.mqtt_ident}"/%s/channel_%i/set" % (d.name, i)')

                        self.log.info("Topic: %s/%s/channel_%i/set" % (prefix, d.name, i))

                        self.client.publish("%s/%s/channel_%s" % (prefix, d.name, i), getJsonMsg(d, i))
                else:
                    self.client.subscribe("%s/%s/set" % (prefix, d.name))
                    self.log.info("Topic: %s/%s/set" % (prefix, d.name))
                    self.client.publish("%s/%s/channel_%s" % (prefix, d.name, 0), getJsonMsg(d, 0))
            except Exception:
                self.log.exception(f"Could not subscribe/publish device {d.name}")

        # MQTT message from OpenHAB for Meross control
        s = f'{self.args.mqtt_ident}/control'
        self.log.info("Topic: " + s)
        self.client.subscribe(s)

    # Message handler from Meross MQTT
    # will be notified when there is a device change anywhere in the cloud
    # async def event_handler(self, push_notification: GenericPushNotification, target_devices: [BaseDevice]):
    # 21 Feb. 2023: Ajouté anager: MerossManager pour retirer erreur du mauvais nombre de parametres
    # event_handler() takes 3 positional arguments but 4 were given
    # https://community.openhab.org/t/meross-python-library-with-mqtt/83362/40?u=denis_lambert
    # manager=None: fonctionne que la librairie passe 2 ou 3 parametres
    async def event_handler(self, push_notification: GenericPushNotification, target_devices: [BaseDevice],
                            manager: MerossManager = None):
        try:
            prefix = self.args.mqtt_ident

            if push_notification.namespace == Namespace.CONTROL_BIND \
                    or push_notification.namespace == Namespace.SYSTEM_ONLINE \
                    or push_notification.namespace == Namespace.HUB_ONLINE:

                self.log.info(f'push notification from namespace  {str(push_notification.namespace)}')

                # TODO: Discovery needed only when device becomes online?
                # TODO add subscribing topic for newly found device
                # d.online_status == OnlineStatus.ONLINE
                await self.manager.async_device_discovery(meross_device_uuid=push_notification.originating_device_uuid)

                # va retourner seulement le device qui possède ce uuid
                # devs = self.manager.find_devices(device_uuids=(push_notification.originating_device_uuid,))
                # await self.subscribe_broker()

            elif push_notification.namespace == Namespace.CONTROL_TOGGLEX:
                if len(target_devices) > 0:
                    if not target_devices[0].check_full_update_done():
                        await target_devices[0].async_update()  # fetch the complete device state.

                    '''
                    # sample logs
                    # WARNING:push notification for perron jaune from namespace  "Namespace.CONTROL_TOGGLEX": {'togglex': [{'onoff': 1, 'lmTime': 1610111826, 'channel': 0}]}
                    # WARNING:push notification for Smart Outdoor Plug 2 from namespace  "Namespace.CONTROL_TOGGLEX": {'togglex': {'onoff': 1, 'lmTime': 1610111898, 'channel': 2}}
                    '''
                    self.log.info(
                        f'push notification for {target_devices[0].name} from namespace  "{str(push_notification.namespace)}": {str(push_notification.raw_data)}')

                    '''
                    # samples topic publishing

                    # meross/perron jaune/channel_0
                    # {"state": "OFF", "type": "mss550x", "ChannelName": "Main channel", "friendlyName": "perron jaune", "online": true}

                    # meross/Smart Outdoor Plug 2/channel_1
                    # {"state": "OFF", "type": "mss620", "ChannelName": "Switch 1", "friendlyName": "Smart Outdoor Plug 2", "online": true}

                    # meross/couleur/channel_0
                    # {"state": "OFF", "type": "msl120j", "ChannelName": "Main channel", "friendlyName": "couleur", "online": true}
                    '''
                    cTog = push_notification.raw_data.get('togglex', None)
                    if type(cTog) is dict:
                        cNo = cTog.get('channel', None)
                    else:
                        cNo = cTog[0]['channel']

                    self.client.publish("%s/%s/channel_%s" % (prefix, target_devices[0].name, cNo),
                                        getJsonMsg(target_devices[0], cNo))

            elif push_notification.namespace == Namespace.CONTROL_LIGHT:
                if len(target_devices) > 0:
                    if not target_devices[0].check_full_update_done():
                        await target_devices[0].async_update()  # fetch the complete device state.
                    '''
                    # sample log
                    # WARNING:push notification for couleur from namespace  "Namespace.CONTROL_LIGHT": {'light': {'transform': -1, 'temperature': 16, 'rgb': 16726272, 'luminance': 2, 'channel': 0, 'capacity': 6}}
                    '''
                    self.log.info(
                        f'push notification for {target_devices[0].name} from namespace  "{str(push_notification.namespace)}": {str(push_notification.raw_data)}')

                    # republier l'etat pour que OpenHAB voie les changements faits depuis l'app Meross
                    cLight = push_notification.raw_data.get('light', None)
                    if type(cLight) is dict:
                        cNo = cLight.get('channel', 0)
                    else:
                        cNo = 0
                    self.client.publish("%s/%s/channel_%s" % (prefix, target_devices[0].name, cNo),
                                        getJsonMsg(target_devices[0], cNo))
            else:
                if len(target_devices) > 0:
                    self.log.warning(
                        f'Unknown push notification for {target_devices[0].name} from namespace  "{str(push_notification.namespace)}": {str(push_notification.raw_data)}')
                return
        except Exception:
            self.log.exception("Unexpected error in push notification event_handler")


def parse_command_line():
    parser = argparse.ArgumentParser(description='Meross MQTT bridge for OpenHAB')

    parser.add_argument('--mqtt-ident', dest='mqtt_ident', help='An unique mqtt ident to populate', default='meross')
    parser.add_argument('--mqtt-server', dest='mqtt_server', help='Hostname or IP address of mqtt server',
                        default='localhost')

    parser.add_argument('--mqtt_usr', dest='mqtt_usr', help='Username for OpenHAB MQTT broker', default=None,
                        required=True)
    parser.add_argument('--mqtt_pswd', dest='mqtt_pswd',
                        help='Password for  OpenHAB MQTT broker (can be specified by environment variable OPENHAB_MQTT_PASSWORD)',
                        default=None, required=True)

    parser.add_argument('-e', '--email', dest='email', help='Email/Username for Meross manager', required=True)
    parser.add_argument('-p', '--password', dest='password',
                        help='Password for Meross manager (can be specified by environment variable MEROSS_PASSWORD)',
                        default=None, required=True)

    parser.add_argument('-l', '--log', dest='logfile', help="Path to logfile")
    parser.add_argument('-v', '--verbose', action='store_true')

    # Setup the HTTP client API from user-password
    # When choosing the API_BASE_URL env var, choose from one of the above based on your location.
    # Asia-Pacific: "iotx-ap.meross.com"
    # Europe: "iotx-eu.meross.com"
    # US: "iotx-us.meross.com"
    parser.add_argument('--api_base_url', dest='api_base_url',
                        help='Meross global region signin path',
                        default=None,
                        required=True)

    return parser.parse_args()


class Runner:

    def __init__(self):
        self.args = parse_command_line()
        self.log = self.setup_logging()
        self.bridge = None

        signal.signal(signal.SIGINT, self.exit_gracefully)
        signal.signal(signal.SIGTERM, self.exit_gracefully)

    def run(self):
        # loop = asyncio.get_event_loop()

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self.bridge = MerossOpenHabBridge(self.args, self.log, loop)

        try:
            loop.run_until_complete(self.bridge.start())
            loop.run_until_complete(self.bridge.consume())
            # asyncio.run(self.bridge.start())
            # asyncio.run(self.bridge.consume())
        except KeyboardInterrupt:
            self.log.info('Interrupted by user, going down ...')
            pass
        finally:
            pass
            loop.run_until_complete(self.bridge.stop())
            loop.close()
        sys.exit(0)

    def exit_gracefully(self, signum, frame):
        self.log.info('captured signal %d' % signum)
        raise SystemExit

    def setup_logging(self):
        if self.args.verbose:
            loglevel = logging.DEBUG
        else:
            loglevel = logging.INFO

        # comment next 2 lines to get logging at stdout when debugging
        for handler in logging.root.handlers[:]:
            logging.root.removeHandler(handler)

        if self.args.logfile:
            logging.basicConfig(level=loglevel, filename=self.args.logfile,
                                format='%(asctime)s %(levelname)-8s %(name)-10s %(message)s')
        else:
            logging.basicConfig(level=loglevel, format='%(asctime)s %(levelname)-8s %(name)-10s %(message)s')

        logging.getLogger("urllib3").setLevel(logging.WARNING)
        logging.getLogger("requests").setLevel(logging.WARNING)
        logging.getLogger("meross").setLevel(logging.INFO)

        return logging.getLogger()


def main():
    Runner().run()


if __name__ == '__main__':
    main()