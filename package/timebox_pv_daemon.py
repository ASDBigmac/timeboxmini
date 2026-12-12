#!/usr/bin/env python3
"""Combined MQTT daemon for the timebox mini with FHEM PV integration.

Listens on config.mqtt_topic + "/in" for display commands (see README)
and on the FHEM PV topics to show battery/PV/grid status automatically.
Replaces running timebox_mqtt_daemon.py and timebox_pv.py separately.
"""
import paho.mqtt.client as mqtt
import config
import timebox
import time
import base64
import io
import json
import ast
import datetime
import sys
import traceback
import os
import logging
import logging.config


logging_conf = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'standard': {
            'format': '%(asctime)-15s - %(process)d [%(levelname)s] %(name)s: %(message)s'
        },
    },
    'handlers': {
        'default': {
            'level': 'WARNING',
            'formatter': 'standard',
            'class': 'logging.StreamHandler',
        },
        'file': {
            'level': 'WARNING',
            'formatter': 'standard',
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': 'debug.log',
            'maxBytes': 10*1024*1024,
            'backupCount': 5,
        },
    },
    'loggers': {
        '': {
            'handlers': ['default', 'file'],
            'level': 'WARNING',
            'propagate': True
        },
    }
}

logging.config.dictConfig(logging_conf)


# FHEM topics providing the PV status values
FHEM_TOPICS = [
    "fhem/PV_Anlage_1/Home_own_consumption_from_battery",
    "fhem/PV_Anlage_1/Home_own_consumption_from_PV",
    "fhem/PV_Anlage_1/Home_own_consumption_from_grid",
    "fhem/PV_Anlage_1/Power_DC_Sum",
    "fhem/PV_Anlage_1/Act_state_of_charge",
    "fhem/PV_Anlage_1/Total_active_power_(powermeter)",
]

# PV state, updated by the FHEM topics
pv_state = {
    'bat': 0.0,
    'pv': 0.0,
    'grid': 0.0,
    'charge': 10.0,
    'dcpower': 0.0,
    'powermeter': 0.0,
    'counter': 0,
}


client = mqtt.Client()
t = timebox.TimeBox()


def handle_action(payload, payload_response):
    """Execute a display action received on timebox/in. Returns the response action."""
    if 'id' in payload:
        payload_response['id'] = payload['id']
    if not 'action' in payload:
        raise Exception("Mandatory field 'action' is missing")
    action = payload['action']
    if action=="show_clock":
        color = None
        if 'color' in payload:
            color = payload['color']
        t.show_clock(color)
    elif action=="set_clock":
            t.set_time(time=datetime.datetime.now()+datetime.timedelta(hours=1))
    elif action=='show_static_image' or action=='show_animated_image':
        if 'path' in payload:
            path = os.path.normpath(payload['path'])
            if not path.split(".")[-1].lower() in ['png', 'bmp', 'gif']:
                # TODO : check is this is robust enough security wise to avoid
                # arbitrary file information leakage
                raise Exception("Unsupported file extension")
            if not os.path.exists(path):
                raise Exception("path %s does not exists"%path)
            if action=='show_static_image':
                t.show_static_image(path) # Seems scary for security
            else:
                t.show_animated_image(path)
        elif 'data' in payload:
            #Base64 encoded gif or png data
            data = io.BytesIO(base64.b64decode(payload['data']))
            if action=='show_static_image':
                t.show_static_image(data)
            else:
                t.show_animated_image(data)
    elif action=='show_text':
        text = []
        for txt, color in payload['text']:
            text.append((txt, color))
        if 'speed' in payload:
            t.show_text(text, font=config.font, speed=payload['speed'])
        else:
            t.show_text(text, font=config.font)
        # Nach dem Lauftext 1s warten, dann Uhr in der Farbe des letzten Text-Segments
        time.sleep(1)
        t.show_clock(text[-1][1])
    elif action=='ack' or action=='exception':
        return None
    else:
        raise Exception("Unknwon action")
    return 'ack'


def handle_fhem(msg):
    """Update PV state from a FHEM topic and update the timebox display."""
    topic = msg.topic
    value = float(msg.payload)
    if topic.endswith('Home_own_consumption_from_battery'):
        pv_state['bat'] = value
    elif topic.endswith('Home_own_consumption_from_PV'):
        pv_state['pv'] = value
    elif topic.endswith('Home_own_consumption_from_grid'):
        pv_state['grid'] = value
    elif topic.endswith('Power_DC_Sum'):
        pv_state['dcpower'] = value
    elif topic.endswith('Act_state_of_charge'):
        pv_state['charge'] = value
    elif topic.endswith('Total_active_power_(powermeter)'):
        pv_state['powermeter'] = value
    else:
        return

    pv_state['counter'] += 1
    if pv_state['counter'] == 2000:
        pv_state['counter'] = 0
        t.set_time(time=datetime.datetime.now()+datetime.timedelta(hours=1))

    bat = pv_state['bat']
    grid = pv_state['grid']
    charge = pv_state['charge']
    dcpower = pv_state['dcpower']
    powermeter = pv_state['powermeter']

    if grid <= 20:
        if bat > 10:
            if topic.endswith('Home_own_consumption_from_battery'):
                t.show_text([("  Draw:" + str(int(bat)) + "W ", 'red'), ("BAT:" + str(int(charge)) + "%", 'yellow')], font=config.font, speed=20)
            t.show_clock('gold')
        else:
            if topic.endswith('Home_own_consumption_from_PV'):
                if powermeter > 0 or charge < 100:
                    t.show_text([("  PV:" + str(int(dcpower)) + "W ", 'green'), ("BAT:" + str(int(charge)) + "%", 'yellow')], font=config.font, speed=20)
                    t.show_clock('green')
                else:
                    t.show_text([("  Feed:" + str(abs(int(powermeter))) + "W ", 'blue')], font=config.font, speed=20)
                    t.show_clock('blue')
    else:
        t.show_clock('darkred')


# The callback for when the client receives a CONNACK response from the server.
def on_connect(client, userdata, flags, rc):
    logging.warning("Connected with result code "+str(rc))
    # Subscribing in on_connect() means that if we lose the connection and
    # reconnect then subscriptions will be renewed.
    client.subscribe(config.mqtt_topic+"/in")
    client.subscribe([(topic, 1) for topic in FHEM_TOPICS])

# The callback for when a PUBLISH message is received from the server.
def on_message(client, userdata, msg):
    logging.debug(msg.topic+" "+str(msg.payload))
    if msg.topic in FHEM_TOPICS:
        try:
            handle_fhem(msg)
        except Exception as e:
            logging.error("Got exception while handling %s : %s : %s"%(msg.topic, e, traceback.format_exc()))
        return
    payload = msg.payload.decode('utf-8', errors='replace')
    payload_response = {'time': str(datetime.datetime.now()+datetime.timedelta(hours=1)) }
    try:
        payload = ast.literal_eval(payload) # Safe to unserialize untrusted data with this
        result = handle_action(payload, payload_response)
        if result is None:
            return
        payload_response['action'] = result
        client.publish(config.mqtt_topic+"/out", payload=json.dumps(payload_response))
    except Exception as e:
        msg = "Got exception : %s : %s"%(e, traceback.format_exc())
        logging.error(msg)
        payload_response['action'] = 'exception'
        payload_response['msg'] = msg
        client.publish(config.mqtt_topic+"/out", payload=json.dumps(payload_response), qos=0, retain=False)


client.on_connect = on_connect
client.on_message = on_message
client.will_set(config.mqtt_topic+"/out", payload=json.dumps({'action': 'daemon_died'}), qos=0, retain=False)

client.connect(config.mqtt_server[0], config.mqtt_server[1], 60)

if __name__ == '__main__':
    for i in range(10):
        try:
            t.connect()
        except Exception as e:
            logging.error("Got exception while attempting to connect to timebox : %s"%e)
            time.sleep(10)
            continue
        break
    t.set_time(time=datetime.datetime.now()+datetime.timedelta(hours=1))
    client.loop_forever()
