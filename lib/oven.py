import threading
import time
import datetime
import logging
import json
import struct
import config
import os
import sys
import digitalio
import busio
import adafruit_bitbangio as bitbangio
import statistics
from pymodbus.client import ModbusSerialClient
from pymodbus.exceptions import ModbusException
from serial import SerialException
import sdm_modbus


log = logging.getLogger(__name__)

class DupFilter(object):
    def __init__(self):
        self.msgs = set()

    def filter(self, record):
        rv = record.msg not in self.msgs
        self.msgs.add(record.msg)
        return rv

class Duplogger():
    def __init__(self):
        self.log = logging.getLogger("%s.dupfree" % (__name__))
        dup_filter = DupFilter()
        self.log.addFilter(dup_filter)
    def logref(self):
        return self.log

duplog = Duplogger().logref()

class Output(object):
    '''This represents a GPIO output that controls a solid
    state relay to turn the kiln elements on and off.
    inputs
        config.gpio_heat
        config.gpio_heat_invert
        config.gpio_emergency
    '''
    def __init__(self):
        self.active = False
        self.heater = digitalio.DigitalInOut(config.gpio_heat) 
        self.heater.direction = digitalio.Direction.OUTPUT 
        self.emergency = digitalio.DigitalInOut(config.gpio_emergency) 
        self.emergency.direction = digitalio.Direction.OUTPUT
        self.off = config.gpio_heat_invert
        self.on = not self.off

    def emergency_set(self,state):
        log.info("emergency relais = %s" %(state))
        self.emergency.value = state

    def heat(self,sleepfor):
        self.heater.value = self.on
        time.sleep(sleepfor)

    def cool(self,sleepfor):
        '''no active cooling, so sleep'''
        self.heater.value = self.off
        time.sleep(sleepfor)

# wrapper for blinka board
class Board(object):
    '''This represents a blinka board where this code
    runs.
    '''
    def __init__(self):
        log.info("board: %s" % (self.name))
        self.temp_sensor.start()

class RealBoard(Board):
    '''Each board has a thermocouple board attached to it.
    Any blinka board that supports SPI can be used. The
    board is automatically detected by blinka.
    '''
    def __init__(self):
        self.name = None
        self.modbus_client = None
        self.meter = None
        self.modbus_lock = threading.Lock()
        self.load_libs()
        if config.modbus or config.modbus_meter_enabled:
            if not self.open_modbus():
                print(f"ERROR: MODBUS - could not connect to {config.modbus_port}", file=sys.stderr)
                sys.exit(1)
        self.temp_sensor = self.choose_tempsensor()
        if isinstance(self.temp_sensor, TemperatureModbus):
            self.temp_sensor.reconnect = self.reconnect_modbus
        Board.__init__(self)

    def load_libs(self):
        import board
        self.name = board.board_id

    def open_modbus(self):
        '''Create the modbus connection. If the SDM72 meter is enabled it owns
        the serial connection and the thermocouple shares its client.
        Returns True if the port is open. Caller must hold modbus_lock
        unless nothing else uses the bus yet (startup).'''
        port = config.modbus_port
        if config.modbus_meter_enabled:
            log.info(f"modbus meter: SDM72 on {port} at {config.modbus_baudrate}, slave {config.modbus_meter_slave}")
            self.meter = sdm_modbus.SDM72(
                device=port,
                baud=config.modbus_baudrate,
                stopbits=1,
                parity="N",
                timeout=0.3,
                unit=config.modbus_meter_slave,
            )
            if not self.meter.connected():
                self.meter.connect()
            self.modbus_client = self.meter.client
            return self.meter.connected()

        log.info(f"modbus: using {port} at {config.modbus_baudrate}")
        self.modbus_client = ModbusSerialClient(
            port=port,
            baudrate=config.modbus_baudrate,
            bytesize=8,
            parity="N",
            stopbits=1,
            timeout=0.3,
        )
        return self.modbus_client.connect()

    def reconnect_modbus(self):
        '''Throw away the modbus client and build a fresh one, like a process
        restart does. pymodbus' own close/reopen may not recover the bus
        after a USB stall (e.g. caused by EMI), a fresh client does.'''
        with self.modbus_lock:
            log.warning("modbus: rebuilding connection on %s" % config.modbus_port)
            try:
                if self.modbus_client is not None:
                    self.modbus_client.close()
            except Exception as e:
                log.error("modbus: error closing old client: %s" % e)
            try:
                ok = self.open_modbus()
            except Exception as e:
                log.error("modbus: could not rebuild connection: %s" % e)
                return False
            self.temp_sensor.client = self.modbus_client
            if ok:
                log.warning("modbus: connection rebuilt, port open")
            else:
                log.error("modbus: connection rebuilt but port not open")
            return ok

    def choose_tempsensor(self):
        if config.max31855:
            return Max31855()
        if config.max31856:
            return Max31856()
        if config.modbus:
            return TemperatureModbus(self.modbus_client, config.modbus_thermo_reg, config.modbus_thermo_slave, self.modbus_lock)

    def read_meter(self):
        if self.meter is None:
            return {}
        with self.modbus_lock:
            try:
                return self.meter.read_all(sdm_modbus.registerType.INPUT)
            except Exception as e:
                log.error("meter read error: %s" % e)
                return {}


class SimulatedBoard(Board):
    '''Simulated board used during simulations.
    See config.simulate
    '''
    def __init__(self):
        self.name = "simulated"
        self.temp_sensor = TempSensorSimulated()
        Board.__init__(self)

    def read_meter(self):
        return {}

class TempSensor(threading.Thread):
    '''Used by the Board class. Each Board must have
    a TempSensor.
    '''
    def __init__(self):
        threading.Thread.__init__(self)
        self.daemon = True
        self.time_step = config.pid_cycle_time
        self.status = ThermocoupleTracker()
        # sensor health, reported to the UI and used for the
        # stale-reading shutoff in Oven.reset_if_emergency()
        self.last_good_read = time.time()
        self.read_errors = 0
        self.last_error = None
        # optional callable that rebuilds the bus connection (set by board)
        self.reconnect = None
        self.reconnects = 0
        self.last_reconnect_attempt = 0

    def seconds_since_good_read(self):
        return time.time() - self.last_good_read

class TempSensorSimulated(TempSensor):
    '''Simulates a temperature sensor '''
    def __init__(self):
        TempSensor.__init__(self)
        self.simulated_temperature = config.sim_t_env
    def temperature(self):
        return self.simulated_temperature
    def seconds_since_good_read(self):
        return 0  # simulated sensor never goes stale

class TempSensorReal(TempSensor):
    '''real temperature sensor that samples continuously
       and averages over a sliding time window'''
    def __init__(self):
        TempSensor.__init__(self)
        self.sleeptime = config.temperature_sample_interval
        self.temptracker = TempTracker()
        self.spi_setup()
        self.cs = digitalio.DigitalInOut(config.spi_cs)

    def spi_setup(self):
        if(hasattr(config,'spi_sclk') and
           hasattr(config,'spi_mosi') and
           hasattr(config,'spi_miso')):
            self.spi = bitbangio.SPI(config.spi_sclk, config.spi_mosi, config.spi_miso)
            log.info("Software SPI selected for reading thermocouple")
        else:
            import board
            self.spi = board.SPI();
            log.info("Hardware SPI selected for reading thermocouple")

    def get_temperature(self):
        '''read temp from tc and convert if needed'''
        try:
            temp = self.raw_temp() # raw_temp provided by subclasses
            if temp is None:
                raise ThermocoupleError("no reading")
            if config.temp_scale.lower() == "f":
                temp = (temp*9/5)+32
            self.status.good()
            self.last_good_read = time.time()
            return temp
        except ThermocoupleError as tce:
            self.read_errors += 1
            self.last_error = tce.message
            if tce.comm:
                # communication errors (e.g. modbus timeout after EMI) are
                # not counted towards the too-many-errors limit. The stale
                # reading watchdog in Oven.reset_if_emergency() handles them.
                log.error("Problem communicating with temp sensor: %s" % (tce.message))
            elif tce.ignore:
                log.error("Problem reading temp (ignored) %s" % (tce.message))
                self.status.good()
            else:
                log.error("Problem reading temp %s" % (tce.message))
                self.status.bad()
        except Exception as e:
            # never let an unexpected error escape: a dead sensor thread
            # leaves the oven running on a frozen temperature
            self.read_errors += 1
            self.last_error = "%s: %s" % (type(e).__name__, e)
            log.exception("Unexpected error reading temp sensor")
        return None

    def temperature(self):
        '''average temp over a duty cycle'''
        return self.temptracker.get_avg_temp()

    def run(self):
        while True:
            try:
                temp = self.get_temperature()
                if temp:
                    self.temptracker.add(temp)
                else:
                    self.maybe_reconnect()
            except Exception:
                log.exception("Unexpected error in temp sensor thread")
            time.sleep(self.sleeptime)

    def maybe_reconnect(self):
        '''rebuild the bus connection while readings keep failing,
        at most every modbus_reconnect_interval seconds'''
        if self.reconnect is None:
            return
        interval = config.modbus_reconnect_interval
        now = time.time()
        if (self.seconds_since_good_read() >= interval and
                now - self.last_reconnect_attempt >= interval):
            self.last_reconnect_attempt = now
            self.reconnects += 1
            log.warning("no temperature reading for %d s, reconnect attempt %d" %
                (self.seconds_since_good_read(), self.reconnects))
            self.reconnect()

class TempTracker(object):
    '''time-based sliding window of temperature samples'''
    def __init__(self):
        self.window = config.temperature_average_window
        self.samples = []  # list of (timestamp, temp)

    def add(self, temp):
        now = time.time()
        self.samples.append((now, temp))
        cutoff = now - self.window
        self.samples = [(t, v) for t, v in self.samples if t >= cutoff]

    def get_avg_temp(self):
        if not self.samples:
            return 0
        # median instead of mean: a single outlier sample must not
        # shift the reading (seen as +-35 deg spikes on relay switching)
        return statistics.median(v for _, v in self.samples)

class ThermocoupleTracker(object):
    '''Keeps sliding window to track successful/failed calls to get temp
       over the last two duty cycles.
    '''
    def __init__(self):
        self.size = max(int(config.temperature_average_window / config.temperature_sample_interval) * 2, 10)
        self.status = [True for _ in range(self.size)]
        self.limit = 30

    def good(self):
        '''True is good!'''
        self.status.append(True)
        del self.status[0]

    def bad(self):
        '''False is bad!'''
        self.status.append(False)
        del self.status[0]

    def error_percent(self):
        errors = sum(i == False for i in self.status) 
        return (errors/self.size)*100

    def over_error_limit(self):
        if self.error_percent() > self.limit:
            return True
        return False

class Max31855(TempSensorReal):
    '''each subclass expected to handle errors and get temperature'''
    def __init__(self):
        TempSensorReal.__init__(self)
        log.info("thermocouple MAX31855")
        import adafruit_max31855
        self.thermocouple = adafruit_max31855.MAX31855(self.spi, self.cs)

    def raw_temp(self):
        try:
            return self.thermocouple.temperature_NIST
        except RuntimeError as rte:
            if rte.args and rte.args[0]:
                raise Max31855_Error(rte.args[0])
            raise Max31855_Error('unknown')

class ThermocoupleError(Exception):
    '''
    thermocouple exception parent class to handle mapping of error messages
    and make them consistent across adafruit libraries. Also set whether
    each exception should be ignored based on settings in config.py.
    '''
    def __init__(self, message):
        self.ignore = False
        # True for errors talking to the sensor (bus/serial), as opposed
        # to the sensor reporting a thermocouple fault
        self.comm = getattr(self, 'comm', False)
        self.message = message
        if not hasattr(self, 'map'):
            self.orig_message = message
            self.map = {}
        self.map_message()
        self.set_ignore()
        super().__init__(self.message)

    def set_ignore(self):
        if self.message == "not connected" and config.ignore_tc_lost_connection == True:
            self.ignore = True
        if self.message == "short circuit" and config.ignore_tc_short_errors == True:
            self.ignore = True
        if self.message == "unknown" and config.ignore_tc_unknown_error == True:
            self.ignore = True
        if self.message == "cold junction range fault" and config.ignore_tc_cold_junction_range_error == True:
            self.ignore = True
        if self.message == "thermocouple range fault" and config.ignore_tc_range_error == True:
            self.ignore = True
        if self.message == "cold junction temp too high" and config.ignore_tc_cold_junction_temp_high == True:
            self.ignore = True
        if self.message == "cold junction temp too low" and config.ignore_tc_cold_junction_temp_low == True:
            self.ignore = True
        if self.message == "thermocouple temp too high" and config.ignore_tc_temp_high == True:
            self.ignore = True
        if self.message == "thermocouple temp too low" and config.ignore_tc_temp_low == True:
            self.ignore = True
        if self.message == "voltage too high or low" and config.ignore_tc_voltage_error == True:
            self.ignore = True

    def map_message(self):
        try:
            self.message = self.map[self.orig_message]
        except KeyError:
            self.message = "unknown"

class Max31855_Error(ThermocoupleError):
    '''
    All children must set self.orig_message and self.map
    '''
    def __init__(self, message):
        self.orig_message = message
        # this purposefully makes "fault reading" and
        # "Total thermoelectric voltage out of range..." unknown errors
        self.map = {
            "thermocouple not connected" : "not connected",
            "short circuit to ground" : "short circuit",
            "short circuit to power" : "short circuit",
            }
        super().__init__(message)

class Max31856_Error(ThermocoupleError):
    def __init__(self, message):
        self.orig_message = message
        self.map = {
            "cj_range" : "cold junction range fault",
            "tc_range" : "thermocouple range fault",
            "cj_high"  : "cold junction temp too high",
            "cj_low"   : "cold junction temp too low",
            "tc_high"  : "thermocouple temp too high",
            "tc_low"   : "thermocouple temp too low",
            "voltage"  : "voltage too high or low", 
            "open_tc"  : "not connected"
            }
        super().__init__(message)

class TemperatureModbus_Error(ThermocoupleError):
    def __init__(self, message):
        self.orig_message = message
        self.map = {
                "modbus": "modbus error",
                "serial": "modbus serial error",
                "value":  "modbus value error",
                "tc1_high": "thermocouple temp too high",
                "tc1_low" : "thermocouple temp too low",
                "tc1_nan" : "thermocouple returned NaN",
                "tc1 error" : "not connected",
            }
        self.comm = message in ("modbus", "serial", "value")
        super().__init__(message)


TC_TYPES = {
    0: "TYPE_J",
    1: "TYPE_K",
    2: "TYPE_T",
    3: "TYPE_N",
    4: "TYPE_E",
    5: "TYPE_B",
    6: "TYPE_R",
    7: "TYPE_S",
}

class TemperatureModbus(TempSensorReal):
    '''each subclass expected to handle errors and get temperature'''
    def __init__(self, modbus_client, reg, slave, lock=None):
        self.client = modbus_client
        self.reg = reg
        self.slave = slave
        self.lock = lock or threading.Lock()
        TempSensorReal.__init__(self)
        log.info(f"thermocouple modbus, using reg {reg} at slave {slave}")
        self.verify_tc_type()

    def verify_tc_type(self):
        """Read TC type from device register 2100 and compare with config."""
        TC_TYPE_REG = 2100
        with self.lock:
            result = self.client.read_holding_registers(TC_TYPE_REG, count=1, slave=self.slave)
        if result.isError():
            log.error(f"Could not read TC type from register {TC_TYPE_REG}: {result}")
            sys.exit(1)

        device_tc_val = result.registers[0]
        device_tc_type = TC_TYPES.get(device_tc_val, f"UNKNOWN({device_tc_val})")
        config_tc_type = config.modbus_thermo_type

        log.info(f"Device TC type: {device_tc_type}, config: {config_tc_type}")

        if device_tc_type != config_tc_type:
            log.error(f"Thermocouple type mismatch! Device: {device_tc_type}, config: {config_tc_type}")
            log.error(f"Update config.modbus_thermo_type or reconfigure the device.")
            sys.exit(1)

        log.info(f"Thermocouple type verified: {device_tc_type}")

    def raw_temp(self):
        try:
            # the read itself must be inside the try: a ModbusIOException
            # (no response) escaping here killed the sensor thread
            with self.lock:
                result = self.client.read_holding_registers(self.reg, count=2, slave=self.slave)
            if result.isError():
                log.error(f"modbus error response: {result}")
                raise TemperatureModbus_Error("modbus")
            registers = result.registers
            raw = struct.pack(">HH", registers[0], registers[1])
            value = struct.unpack(">f", raw)[0]

            log.info(f"modbus got temp: {value}")

            import math
            if math.isnan(value):
                raise TemperatureModbus_Error("tc1_nan")
            if value > 1500.0:
                raise TemperatureModbus_Error("tc1_high")
            if value < -10.0:
                raise TemperatureModbus_Error("tc1_low")

            return value
        except ModbusException as e:
            log.error(f"modbus exception: {e}")
            raise TemperatureModbus_Error("modbus")
        except SerialException as e:
            log.error(f"serial exception: {e}")
            raise TemperatureModbus_Error("serial")
        except (ValueError, struct.error) as e:
            log.error(f"decode error: {e}")
            raise TemperatureModbus_Error("value")

class Max31856(TempSensorReal):
    '''each subclass expected to handle errors and get temperature'''
    def __init__(self):
        TempSensorReal.__init__(self)
        log.info("thermocouple MAX31856")
        import adafruit_max31856
        self.thermocouple = adafruit_max31856.MAX31856(self.spi,self.cs,
                                        thermocouple_type=config.thermocouple_type)
        if (config.ac_freq_50hz == True):
            self.thermocouple.noise_rejection = 50
        else:
            self.thermocouple.noise_rejection = 60

    def raw_temp(self):
        # The underlying adafruit library does not throw exceptions
        # for thermocouple errors. Instead, they are stored in 
        # dict named self.thermocouple.fault. Here we check that
        # dict for errors and raise an exception.
        # and raise Max31856_Error(message)
        temp = self.thermocouple.temperature
        for k,v in self.thermocouple.fault.items():
            if v:
                raise Max31856_Error(k)
        return temp

class Oven(threading.Thread):
    '''parent oven class. this has all the common code
       for either a real or simulated oven'''
    def __init__(self):
        threading.Thread.__init__(self)
        self.daemon = True
        self.temperature = 0
        self.time_step = config.pid_cycle_time
        # why the last run ended (shown in UI/telegram), and a heartbeat of
        # the control loop so an external watchdog can detect a hung loop
        self.abort_reason = None
        self.last_loop = time.time()
        self.reset()

    def reset(self):
        self.cost = 0
        self.state = "IDLE"
        self.profile = None
        self.start_time = 0
        self.runtime = 0
        self.totaltime = 0
        self.target = 0
        self.heat = 0
        self.heat_rate = -1
        self.heat_rate_temps = []
        self.pid = PID(ki=config.pid_ki, kd=config.pid_kd, kp=config.pid_kp)
        self.catching_up = False
        self.emergency_trigger()

    @staticmethod
    def get_start_from_temperature(profile, temp):
        target_temp = profile.get_target_temperature(0)
        if temp > target_temp + 5:
            startat = profile.find_next_time_from_temperature(temp)
            log.info("seek_start is in effect, starting at: {} s, {} deg".format(round(startat), round(temp)))
        else:
            startat = 0
        return startat

    def set_heat_rate(self,runtime,temp):
        '''heat rate via least-squares linear regression, in degrees/hour'''
        numtemps = 180
        if temp <= 0:
            return
        # one entry per runtime: update temp if same timestamp
        if self.heat_rate_temps and self.heat_rate_temps[-1][0] == runtime:
            self.heat_rate_temps[-1] = (runtime, temp)
            return
        self.heat_rate_temps.append((runtime,temp))

        if len(self.heat_rate_temps) > numtemps:
            self.heat_rate_temps = self.heat_rate_temps[-numtemps:]

        n = len(self.heat_rate_temps)
        if n < 10:
            return

        times = [s[0] for s in self.heat_rate_temps]
        temps = [s[1] for s in self.heat_rate_temps]
        t_mean = sum(times) / n
        temp_mean = sum(temps) / n
        num = sum((t - t_mean) * (v - temp_mean) for t, v in self.heat_rate_temps)
        den = sum((t - t_mean) ** 2 for t in times)
        if den > 0:
            self.heat_rate = (num / den) * 3600

        log.debug("heat_rate: n=%d t_range=%.1f-%.1f temp_range=%.1f-%.1f slope=%.1f deg/h den=%.4f" %
            (n, times[0], times[-1], min(temps), max(temps), self.heat_rate, den))

    def run_profile(self, profile, startat=0, allow_seek=True):
        log.debug('run_profile run on thread' + threading.current_thread().name)
        runtime = startat * 60
        if allow_seek:
            if self.state == 'IDLE':
                if config.seek_start:
                    temp = self.board.temp_sensor.temperature()  # Defined in a subclass
                    runtime += self.get_start_from_temperature(profile, temp)

        self.reset()
        self.startat = startat * 60
        self.runtime = runtime
        self.start_time = datetime.datetime.now() - datetime.timedelta(seconds=self.startat)
        self.profile = profile
        self.totaltime = profile.get_duration()
        self.state = "RUNNING"
        self.abort_reason = None
        log.info("Running schedule %s starting at %d minutes" % (profile.name,startat))
        self.emergency_release()
        log.info("Starting")
        
    def abort_run(self, reason=None):
        if reason and self.state != "IDLE":
            self.abort_reason = reason
            log.info("aborting run: %s" % reason)
        self.reset()
        self.save_automatic_restart_state()
        self.emergency_trigger()

    def get_start_time(self):
        return datetime.datetime.now() - datetime.timedelta(milliseconds = self.runtime * 1000)

    def kiln_must_catch_up(self):
        '''shift the whole schedule forward in time by one time_step
        to wait for the kiln to catch up'''
        if config.kiln_must_catch_up == True:
            temp = self.board.temp_sensor.temperature() + \
                config.thermocouple_offset
            # kiln too cold, wait for it to heat up
            if self.target - temp > config.pid_control_window:
                log.info("kiln must catch up, too cold, shifting schedule")
                self.start_time = self.get_start_time()
                self.catching_up = True;
                return
            # kiln too hot, wait for it to cool down
            if temp - self.target > config.pid_control_window:
                log.info("kiln must catch up, too hot, shifting schedule")
                self.start_time = self.get_start_time()
                self.catching_up = True;
                return
            self.catching_up = False;

    def update_runtime(self):

        runtime_delta = datetime.datetime.now() - self.start_time
        if runtime_delta.total_seconds() < 0:
            runtime_delta = datetime.timedelta(0)

        self.runtime = runtime_delta.total_seconds()

    def update_target_temp(self):
        self.target = self.profile.get_target_temperature(self.runtime)

    def reset_if_emergency(self):
        '''reset if the temperature is way TOO HOT, or other critical errors detected'''
        if (self.board.temp_sensor.temperature() + config.thermocouple_offset >=
            config.emergency_shutoff_temp):
            log.info("emergency!!! temperature too high")
            if config.ignore_temp_too_high == False:
                self.abort_run("temperature too high (>= %s)" % config.emergency_shutoff_temp)
        
        if self.board.temp_sensor.status.over_error_limit():
            log.info("emergency!!! too many errors in a short period")
            if config.ignore_tc_too_many_errors == False:
                self.abort_run("too many thermocouple errors")

        # no fresh temperature reading for too long: the controller is
        # running blind on the last value, so cut the heat
        sensor = self.board.temp_sensor
        if hasattr(sensor, 'seconds_since_good_read'):
            age = sensor.seconds_since_good_read()
            if age >= config.temperature_stale_shutoff:
                log.error("emergency!!! no temperature reading for %d s (last error: %s), shutting down" %
                    (age, sensor.last_error))
                self.abort_run("no temperature reading for %d s (%s)" % (age, sensor.last_error))

    def reset_if_schedule_ended(self):
        if self.runtime > self.totaltime:
            log.info("schedule ended, shutting down")
            log.info("total cost = %s%.2f" % (config.currency_type,self.cost))
            self.abort_run("schedule ended")

    def update_cost(self):
        if self.heat:
            cost = (config.kwh_rate * config.kw_elements) * ((self.heat)/3600)
        else:
            cost = 0
        self.cost = self.cost + cost

    def get_state(self):
        temp = 0
        try:
            temp = self.board.temp_sensor.temperature() + config.thermocouple_offset
        except AttributeError as error:
            # this happens at start-up with a simulated oven
            temp = 0
            pass

        self.set_heat_rate(self.runtime,temp)

        target_heat_rate = 0
        if self.profile and self.runtime <= self.totaltime:
            (prev_point, next_point) = self.profile.get_surrounding_points(self.runtime)
            if next_point[0] != prev_point[0]:
                target_heat_rate = ((next_point[1] - prev_point[1]) / (next_point[0] - prev_point[0])) * 3600

        state = {
            'cost': self.cost,
            'runtime': self.runtime,
            'temperature': temp,
            'target': self.target,
            'state': self.state,
            'heat': self.heat,
            'heat_rate': self.heat_rate,
            'target_heat_rate': target_heat_rate,
            'totaltime': self.totaltime,
            'kwh_rate': config.kwh_rate,
            'currency_type': config.currency_type,
            'profile': self.profile.name if self.profile else None,
            'pidstats': self.pid.pidstats,
            'catching_up': self.catching_up,
            'abort_reason': self.abort_reason,
            'last_loop_age': time.time() - self.last_loop,
        }
        sensor = getattr(getattr(self, 'board', None), 'temp_sensor', None)
        if sensor is not None and hasattr(sensor, 'seconds_since_good_read'):
            state['sensor_age'] = sensor.seconds_since_good_read()
            state['sensor_errors'] = sensor.read_errors
            state['sensor_last_error'] = sensor.last_error
            state['sensor_reconnects'] = getattr(sensor, 'reconnects', 0)
            state['sensor_stale_warning'] = config.temperature_stale_warning
            state['sensor_stale_shutoff'] = config.temperature_stale_shutoff
        return state

    def save_state(self):
        with open(config.automatic_restart_state_file, 'w', encoding='utf-8') as f:
            json.dump(self.get_state(), f, ensure_ascii=False, indent=4)

    def state_file_is_old(self):
        '''returns True is state files is older than 15 mins default
                   False if younger
                   True if state file cannot be opened or does not exist
        '''
        if os.path.isfile(config.automatic_restart_state_file):
            state_age = os.path.getmtime(config.automatic_restart_state_file)
            now = time.time()
            minutes = (now - state_age)/60
            if(minutes <= config.automatic_restart_window):
                return False
        return True

    def save_automatic_restart_state(self):
        # only save state if the feature is enabled
        if not config.automatic_restarts == True:
            return False
        self.save_state()

    def should_i_automatic_restart(self):
        # only automatic restart if the feature is enabled
        if not config.automatic_restarts == True:
            return False
        if self.state_file_is_old():
            duplog.info("automatic restart not possible. state file does not exist or is too old.")
            return False

        with open(config.automatic_restart_state_file) as infile:
            d = json.load(infile)
        if d["state"] != "RUNNING":
            duplog.info("automatic restart not possible. state = %s" % (d["state"]))
            return False
        return True

    def automatic_restart(self):
        with open(config.automatic_restart_state_file) as infile: d = json.load(infile)
        startat = d["runtime"]/60
        filename = "%s.json" % (d["profile"])
        profile_path = os.path.abspath(os.path.join(os.path.dirname( __file__ ), '..', 'storage','profiles',filename))

        if not os.path.isfile(profile_path):
            log.error("automatic restart not possible, profile file missing: %s" % profile_path)
            # mark the saved state IDLE so we don't retry every second
            self.reset()
            self.save_automatic_restart_state()
            return

        log.info("automatically restarting profile = %s at minute = %d" % (profile_path,startat))
        with open(profile_path) as infile:
            profile_json = json.dumps(json.load(infile))
        profile = Profile(profile_json)
        self.run_profile(profile, startat=startat, allow_seek=False)  # We don't want a seek on an auto restart.
        self.cost = d["cost"]
        time.sleep(1)
        self.ovenwatcher.record(profile)

    def set_ovenwatcher(self,watcher):
        log.info("ovenwatcher set in oven class")
        self.ovenwatcher = watcher

    def run(self):
        while True:
            try:
                self.run_once()
            except Exception:
                # never let the control thread die: the web UI would keep
                # accepting commands while nothing controls the kiln.
                # Fail safe: stop the run and cut the heat.
                log.exception("Unexpected error in oven control loop, aborting run")
                try:
                    self.abort_run("control loop error")
                except Exception:
                    log.exception("abort_run failed")
                time.sleep(1)

    def run_once(self):
        self.last_loop = time.time()
        log.debug('Oven running on ' + threading.current_thread().name)
        if self.state == "IDLE":
            if self.should_i_automatic_restart() == True:
                self.automatic_restart()
            time.sleep(1)
            return
        if self.state == "PAUSED":
            self.start_time = self.get_start_time()
            self.update_runtime()
            self.update_target_temp()
            self.heat_then_cool()
            self.reset_if_emergency()
            self.reset_if_schedule_ended()
            return
        if self.state == "RUNNING":
            self.update_cost()
            self.save_automatic_restart_state()
            self.kiln_must_catch_up()
            self.update_runtime()
            self.update_target_temp()
            self.heat_then_cool()
            self.reset_if_emergency()
            self.reset_if_schedule_ended()

class SimulatedOven(Oven):

    def __init__(self):
        self.board = SimulatedBoard()
        self.t_env = config.sim_t_env
        self.c_heat = config.sim_c_heat
        self.c_oven = config.sim_c_oven
        self.p_heat = config.sim_p_heat
        self.R_o_nocool = config.sim_R_o_nocool
        self.R_ho_noair = config.sim_R_ho_noair
        self.R_ho = self.R_ho_noair
        self.speedup_factor = config.sim_speedup_factor

        # set temps to the temp of the surrounding environment
        self.t = config.sim_t_env  # deg C or F temp of oven
        self.t_h = self.t_env #deg C temp of heating element

        super().__init__()

        self.start_time = self.get_start_time();

        # start thread
        self.start()
        log.info("SimulatedOven started")

    # runtime is in sped up time, start_time is actual time of day
    def get_start_time(self):
        return datetime.datetime.now() - datetime.timedelta(milliseconds = self.runtime * 1000 / self.speedup_factor)

    def update_runtime(self):
        runtime_delta = datetime.datetime.now() - self.start_time
        if runtime_delta.total_seconds() < 0:
            runtime_delta = datetime.timedelta(0)

        self.runtime = runtime_delta.total_seconds() * self.speedup_factor

    def update_target_temp(self):
        self.target = self.profile.get_target_temperature(self.runtime)

    def heating_energy(self,pid):
        # using pid here simulates the element being on for
        # only part of the time_step
        self.Q_h = self.p_heat * self.time_step * pid

    def temp_changes(self):
        #temperature change of heat element by heating
        self.t_h += self.Q_h / self.c_heat

        #energy flux heat_el -> oven
        self.p_ho = (self.t_h - self.t) / self.R_ho

        #temperature change of oven and heating element
        self.t += self.p_ho * self.time_step / self.c_oven
        self.t_h -= self.p_ho * self.time_step / self.c_heat

        #temperature change of oven by cooling to environment
        self.p_env = (self.t - self.t_env) / self.R_o_nocool
        self.t -= self.p_env * self.time_step / self.c_oven
        self.temperature = self.t
        self.board.temp_sensor.simulated_temperature = self.t

    def heat_then_cool(self):
        now_simulator = self.start_time + datetime.timedelta(milliseconds = self.runtime * 1000)
        pid = self.pid.compute(self.target,
                               self.board.temp_sensor.temperature() +
                               config.thermocouple_offset, now_simulator)

        heat_on = float(self.time_step * pid)
        heat_off = float(self.time_step * (1 - pid))

        self.heating_energy(pid)
        self.temp_changes()

        # self.heat is for the front end to display if the heat is on
        self.heat = 0.0
        if heat_on > 0:
            self.heat = heat_on

        log.info("simulation: -> %dW heater: %.0f -> %dW oven: %.0f -> %dW env" % (int(self.p_heat * pid),
            self.t_h,
            int(self.p_ho),
            self.t,
            int(self.p_env)))

        time_left = self.totaltime - self.runtime

        try:
            log.info("temp=%.2f, target=%.2f, error=%.2f, pid=%.2f, p=%.2f, i=%.2f, d=%.2f, heat_on=%.2f, heat_off=%.2f, run_time=%d, total_time=%d, time_left=%d" %
                (self.pid.pidstats['ispoint'],
                self.pid.pidstats['setpoint'],
                self.pid.pidstats['err'],
                self.pid.pidstats['pid'],
                self.pid.pidstats['p'],
                self.pid.pidstats['i'],
                self.pid.pidstats['d'],
                heat_on,
                heat_off,
                self.runtime,
                self.totaltime,
                time_left))
        except KeyError:
            pass

        # we don't actually spend time heating & cooling during
        # a simulation, so sleep.
        time.sleep(self.time_step / self.speedup_factor)

    def emergency_trigger(self):
        log.info("emergency triggered -> heating disabled.")

    def emergency_release(self):
        log.info("emergency released -> heating enabled.")

class RealOven(Oven):

    def __init__(self):
        self.board = RealBoard()
        self.output = Output()
        self.reset()

        # call parent init
        Oven.__init__(self)

        # start thread
        self.start()

    def reset(self):
        super().reset()
        self.output.cool(0)

    def heat_then_cool(self):
        pid = self.pid.compute(self.target,
                               self.board.temp_sensor.temperature() +
                               config.thermocouple_offset, datetime.datetime.now())

        heat_on = float(self.time_step * pid)
        heat_off = float(self.time_step * (1 - pid))

        # self.heat is for the front end to display if the heat is on
        self.heat = 0.0
        if heat_on > 0:
            self.heat = 1.0

        if heat_on:
            self.output.heat(heat_on)
        if heat_off:
            self.output.cool(heat_off)
        time_left = self.totaltime - self.runtime
        try:
            log.info("temp=%.2f, target=%.2f, error=%.2f, pid=%.2f, p=%.2f, i=%.2f, d=%.2f, heat_on=%.2f, heat_off=%.2f, run_time=%d, total_time=%d, time_left=%d" %
                (self.pid.pidstats['ispoint'],
                self.pid.pidstats['setpoint'],
                self.pid.pidstats['err'],
                self.pid.pidstats['pid'],
                self.pid.pidstats['p'],
                self.pid.pidstats['i'],
                self.pid.pidstats['d'],
                heat_on,
                heat_off,
                self.runtime,
                self.totaltime,
                time_left))
        except KeyError:
            pass

    def emergency_trigger(self):
        log.info("emergency triggered -> heating disabled.")
        self.output.emergency_set(0)

    def emergency_release(self):
        log.info("emergency released -> heating enabled.")
        self.output.emergency_set(1)

class Profile():
    def __init__(self, json_data):
        obj = json.loads(json_data)
        self.name = obj["name"]
        self.data = sorted(obj["data"])

    def get_duration(self):
        return max([t for (t, x) in self.data])

    #  x = (y-y1)(x2-x1)/(y2-y1) + x1
    @staticmethod
    def find_x_given_y_on_line_from_two_points(y, point1, point2):
        if point1[0] > point2[0]: return 0  # time2 before time1 makes no sense in kiln segment
        if point1[1] >= point2[1]: return 0 # Zero will crach. Negative temeporature slope, we don't want to seek a time.
        x = (y - point1[1]) * (point2[0] -point1[0] ) / (point2[1] - point1[1]) + point1[0]
        return x

    def find_next_time_from_temperature(self, temperature):
        time = 0 # The seek function will not do anything if this returns zero, no useful intersection was found
        for index, point2 in enumerate(self.data):
            if point2[1] >= temperature:
                if index > 0: #  Zero here would be before the first segment
                    if self.data[index - 1][1] <= temperature: # We have an intersection
                        time = self.find_x_given_y_on_line_from_two_points(temperature, self.data[index - 1], point2)
                        if time == 0:
                            if self.data[index - 1][1] == point2[1]: # It's a flat segment that matches the temperature
                                time = self.data[index - 1][0]
                                break

        return time

    def get_surrounding_points(self, time):
        if time > self.get_duration():
            return (None, None)

        prev_point = None
        next_point = None

        for i in range(len(self.data)):
            if time < self.data[i][0]:
                prev_point = self.data[i-1]
                next_point = self.data[i]
                break

        return (prev_point, next_point)

    def get_target_temperature(self, time):
        if time > self.get_duration():
            return 0

        (prev_point, next_point) = self.get_surrounding_points(time)

        incl = float(next_point[1] - prev_point[1]) / float(next_point[0] - prev_point[0])
        temp = prev_point[1] + (time - prev_point[0]) * incl
        return temp


class PID():

    def __init__(self, ki=1, kp=1, kd=1):
        self.ki = ki
        self.kp = kp
        self.kd = kd
        self.lastNow = datetime.datetime.now()
        self.iterm = 0
        self.lastErr = 0
        self.lastInput = None
        self.dInputFiltered = 0
        self.pidstats = {}

    # FIX - this was using a really small window where the PID control
    # takes effect from -1 to 1. I changed this to various numbers and
    # settled on -50 to 50 and then divide by 50 at the end. This results
    # in a larger PID control window and much more accurate control...
    # instead of what used to be binary on/off control.
    def scheduled_gains(self, setpoint):
        '''Gain scheduling: at low temperatures heat only reaches the
        thermocouple by convection, so the loop has a long dead time and
        the kiln barely loses heat; the normal gains then oscillate.
        Below pid_low_temp_full the low-temp gains are used, above
        pid_low_temp_end the normal gains, linear blend in between.
        Disabled (normal gains everywhere) if the settings are missing.'''
        kp_low = getattr(config, 'pid_kp_low', None)
        ki_low = getattr(config, 'pid_ki_low', None)
        t_full = getattr(config, 'pid_low_temp_full', None)
        t_end = getattr(config, 'pid_low_temp_end', None)
        if None in (kp_low, ki_low, t_full, t_end) or setpoint >= t_end:
            return self.kp, self.ki
        if setpoint <= t_full or t_end <= t_full:
            return kp_low, ki_low
        f = (setpoint - t_full) / (t_end - t_full)
        # blend the integral gain (1/ki), not ki itself
        return (kp_low + f * (self.kp - kp_low),
                1 / (1 / ki_low + f * (1 / self.ki - 1 / ki_low)))

    def compute(self, setpoint, ispoint, now):
        timeDelta = (now - self.lastNow).total_seconds()
        kp, ki = self.scheduled_gains(setpoint)

        window_size = 100

        error = float(setpoint - ispoint)

        # this removes the need for config.stop_integral_windup
        # it turns the controller into a binary on/off switch
        # any time it's outside the window defined by
        # config.pid_control_window
        icomp = 0
        output = 0
        out4logs = 0
        dErr = 0

        # derivative on measurement (no kick from setpoint changes),
        # low-pass filtered so sensor noise is not amplified by kd.
        # updated every cycle so it is valid when entering the window.
        if self.lastInput is not None and timeDelta > 0:
            dInput = (ispoint - self.lastInput) / timeDelta
            tau = getattr(config, 'pid_kd_filter_time', 0)
            alpha = timeDelta / (tau + timeDelta)
            self.dInputFiltered += alpha * (dInput - self.dInputFiltered)
        self.lastInput = ispoint

        if error < (-1 * config.pid_control_window):
            log.info("kiln outside pid control window, max cooling")
            output = 0
            # it is possible to set self.iterm=0 here and also below
            # but I dont think its needed
        elif error > (1 * config.pid_control_window):
            log.info("kiln outside pid control window, max heating")
            output = 1
            if config.throttle_below_temp and config.throttle_percent:
                if setpoint <= config.throttle_below_temp:
                    output = config.throttle_percent/100
                    log.info("max heating throttled at %d percent below %d degrees to prevent overshoot" % (config.throttle_percent,config.throttle_below_temp))
        else:
            icomp = (error * timeDelta * (1/ki))
            self.iterm += icomp
            # anti windup: the integral alone can never exceed full output
            self.iterm = sorted([-1 * window_size, self.iterm, window_size])[1]
            dErr = -self.dInputFiltered
            output = kp * error + self.iterm + self.kd * dErr
            output = sorted([-1 * window_size, output, window_size])[1]
            out4logs = output
            output = float(output / window_size)
            
        self.lastErr = error
        self.lastNow = now

        # no active cooling
        if output < 0:
            output = 0

        self.pidstats = {
            'time': time.mktime(now.timetuple()),
            'timeDelta': timeDelta,
            'setpoint': setpoint,
            'ispoint': ispoint,
            'err': error,
            'errDelta': dErr,
            'p': kp * error,
            'i': self.iterm,
            'd': self.kd * dErr,
            'kp': kp,
            'ki': ki,
            'kd': self.kd,
            'pid': out4logs,
            'out': output,
        }

        return output
