import numpy as np

from pymodaq_utils.utils import ThreadCommand
from pymodaq_data.data import DataToExport, Axis
from pymodaq_gui.parameter import Parameter

from pymodaq.control_modules.viewer_utility_classes import DAQ_Viewer_base, comon_parameters, main
from pymodaq.utils.data import DataFromPlugins

from pymodaq_plugins_srs_RGA.hardware.wrapper import RGAWrapper
from pymodaq_plugins_srs_RGA.utils import Config
config = Config()


class DAQ_1DViewer_RGA_Spectrum(DAQ_Viewer_base):
    """ Instrument plugin class for a 1D viewer.

    Acquires a full mass spectrum (intensity vs mass) from an SRS RGA, either as an
    analog scan or as a histogram scan (one point per amu).

    This object inherits all functionalities to communicate with PyMoDAQ's DAQ_Viewer module through inheritance via
    DAQ_Viewer_base. It makes a bridge between the DAQ_Viewer module and the Python wrapper of a particular instrument.

    Tested with: SRS RGA (srsinst.rga 0.3.5)

    Attributes:
    -----------
    controller: RGAWrapper
        Wrapper around srsinst.rga.RGA100 (see pymodaq_plugins_srs_RGA.hardware.wrapper)
    x_axis: Axis
        Mass axis (amu) of the last / expected scan
    conversion_factor: float
        Factor applied to the raw ion current (units of 0.1 fA) to get the displayed unit
    """
    params = comon_parameters + [
        # {'title': 'COM:', 'name': 'com_port', 'type': 'list',
        #  'limits': RGAWrapper.get_available_ports()},
        {'title': 'COM', 'name':  'com_port', 'type': 'list', 'limits': config['com_ports'], 'value':config['com_ports'][0]},     
        {'title': 'Filament (emission current, mA):', 'name': 'filament', 'type': 'float', 'value': 1.0,
         'default': 1.0, 'min': 0, 'max': 3.5},
        {'title': 'CEM voltage (V):', 'name': 'cem', 'type': 'int', 'value': 0,
         'default': 0, 'min': 0, 'max': 2000},
        {'title': 'Scan type:', 'name': 'scan_type', 'type': 'list', 'value': 'Analog',
         'limits': ['Analog', 'Histogram']},
        {'title': 'Start mass (amu):', 'name': 'start_mass', 'type': 'int', 'value': 1,
         'default': 1, 'min': 1, 'max': 300},
        {'title': 'Stop mass (amu):', 'name': 'stop_mass', 'type': 'int', 'value': 50,
         'default': 50, 'min': 1, 'max': 300},
        {'title': 'Scan Speed (0 slowest - 9 fastest):', 'name': 'scan_speed', 'type': 'int', 'value': 4,
         'default': 4, 'min': 0, 'max': 9},
        {'title': 'Steps per amu (analog only):', 'name': 'scan_resolution', 'type': 'int', 'value': 10,
         'default': 10, 'min': 10, 'max': 25},
        {'title': 'Units:', 'name': 'units', 'type': 'list', 'value': 'fA', 'limits': ['fA', 'torr']},
    ]

    # srsinst's set_parameters() needs a steps_per_amu value even for a histogram scan
    # (which always gives one point per amu); the library default is used.
    HISTOGRAM_STEPS_PER_AMU = 10

    def ini_attributes(self):
        self.controller: RGAWrapper = None
        self.x_axis: Axis = None
        self.conversion_factor = 0.1
        self.selected_unit = 'fA'

    # ------------------------------------------------------------------ helpers
    def _status(self, msg):
        self.emit_status(ThreadCommand('Update_Status', [msg, 'log']))

    def _check_set_status(self, component, what):
        """The RGA returns an error status byte after each set command."""
        status = getattr(component, 'last_set_status', 0)
        if status:
            self._status(f'RGA reported error status {status} after setting {what}')

    def get_conversion_factor(self):
        self.selected_unit = self.settings.child('units').value()
        if self.selected_unit == 'fA':
            return 0.1  # raw RGA values are in units of 0.1 fA
        elif self.selected_unit == 'torr':
            return self.controller.pressure.get_partial_pressure_sensitivity_in_torr()
        else:
            raise ValueError(f"Unsupported unit: {self.selected_unit}")

    def get_scan_settings(self):
        """Read and validate the scan settings.

        Returns
        -------
        scan_type, start_mass, stop_mass, speed, steps_per_amu
        """
        scan_type = self.settings.child('scan_type').value()
        start = int(self.settings.child('start_mass').value())
        stop = int(self.settings.child('stop_mass').value())
        speed = int(self.settings.child('scan_speed').value())
        res = int(self.settings.child('scan_resolution').value())

        max_mass = self.controller.scan.get_max_mass() if self.controller is not None else 300
        if stop > max_mass:
            self._status(f'Stop mass {stop} > instrument maximum {max_mass}: using {max_mass}')
            stop = max_mass
        if stop <= start:
            raise ValueError(f'Stop mass ({stop}) must be greater than start mass ({start})')

        if scan_type == 'Histogram':
            res = self.HISTOGRAM_STEPS_PER_AMU
        return scan_type, start, stop, speed, res

    @staticmethod
    def _make_axis(mass_axis):
        return Axis(data=np.asarray(mass_axis, dtype=float), label='Mass', units='amu', index=0)

    # ------------------------------------------------------------------ PyMoDAQ interface
    def commit_settings(self, param: Parameter):
        """Apply the consequences of a change of value in the detector settings

        Parameters
        ----------
        param: Parameter
            A given parameter (within detector_settings) whose value has been changed by the user
        """
        name = param.name()

        if name == 'scan_type':
            # steps per amu only makes sense for an analog scan
            self.settings.child('scan_resolution').setOpts(enabled=(param.value() == 'Analog'))

        if self.controller is None:
            return

        try:
            if name == "filament":
                self.controller.ionizer.emission_current = float(param.value())
                self._check_set_status(self.controller.ionizer, 'emission current')
            elif name == "cem":
                self.controller.cem.voltage = int(param.value())
                self._check_set_status(self.controller.cem, 'CEM voltage')
            elif name == "units":
                self.conversion_factor = self.get_conversion_factor()
            # scan_type, start/stop mass, speed and resolution are applied at each grab
        except Exception as e:
            self._status(f'Could not apply "{name}": {e}')

    def ini_detector(self, controller=None):
        """Detector communication initialization

        Parameters
        ----------
        controller: (object)
            custom object of a PyMoDAQ plugin (Slave case). None if only one actuator/detector by controller
            (Master case)

        Returns
        -------
        info: str
        initialized: bool
            False if initialization failed otherwise True
        """
        self.ini_detector_init(controller)
        if self.is_master:
            try:
                self.controller = RGAWrapper(port=self.settings.child('com_port').value())
                initialized = self.controller.is_connected()
            except Exception as e:
                self.controller = None
                return f'Could not connect to the RGA: {e}', False
            if initialized:
                self.controller.filament.turn_on(float(self.settings.child('filament').value()))
                self._check_set_status(self.controller.filament, 'filament')
        else:
            self.controller = controller
            initialized = True

        if not initialized:
            return 'RGA not connected', False

        # Limit the mass range to what the instrument supports (RGA100: 100, RGA200: 200, RGA300: 300)
        try:
            max_mass = self.controller.scan.get_max_mass()
            for n in ('start_mass', 'stop_mass'):
                self.settings.child(n).setLimits((1, max_mass))
        except Exception as e:
            self._status(f'Could not read the maximum mass: {e}')

        self.settings.child('scan_resolution').setOpts(
            enabled=(self.settings.child('scan_type').value() == 'Analog'))

        self.conversion_factor = self.get_conversion_factor()

        # Initialize the viewer panel with the future type of data
        try:
            scan_type, start, stop, speed, res = self.get_scan_settings()
            step = 1.0 / res if scan_type == 'Analog' else 1.0
            self.x_axis = self._make_axis(np.arange(start, stop + step / 2.0, step))
        except Exception:
            self.x_axis = self._make_axis(np.arange(1, 51, 0.1))

        self.dte_signal_temp.emit(DataToExport(name='RGA Spectrum',
                                               data=[DataFromPlugins(name='Spectrum',
                                                                     data=[np.zeros(len(self.x_axis.get_data()))],
                                                                     dim='Data1D', labels=['Spectrum'],
                                                                     axes=[self.x_axis])]))

        try:
            model, serial, firmware = self.controller.check_id()
            info = f'SRS {model} (S/N {serial}, fw {firmware})'
        except Exception:
            info = 'SRS RGA Spectrum'
        return info, initialized

    def close(self):
        """Terminate the communication protocol"""
        if self.is_master and self.controller is not None:
            try:
                self.controller.filament.turn_off()
                self.controller.cem.voltage = 0
            except Exception as e:
                self._status(f'Error while switching off: {e}')
            finally:
                self.controller.disconnect()
                self.controller = None

    def grab_data(self, Naverage=1, **kwargs):
        """Start a grab from the detector (blocking: one full scan)

        Parameters
        ----------
        Naverage: int
            Number of hardware averaging (not implemented)
        kwargs: dict
            others optionals arguments
        """
        try:
            scan_type, start, stop, speed, res = self.get_scan_settings()
            analog = scan_type == 'Analog'

            if self.controller.ionizer.emission_current == 0:
                self._status('Warning: the filament is off, the spectrum will be empty.')

            scan = self.controller.scan
            scan.set_parameters(start, stop, speed, res)

            raw = scan.get_analog_scan() if analog else scan.get_histogram_scan()
            y = np.asarray(raw, dtype=float) * self.conversion_factor

            # get_mass_axis must be called after set_parameters (and consistently with the scan type)
            mass_axis = np.asarray(scan.get_mass_axis(analog), dtype=float)
            if len(mass_axis) != len(y):
                self._status(f'Mass axis ({len(mass_axis)}) and data ({len(y)}) lengths differ, rescaling axis')
                mass_axis = np.linspace(start, stop, len(y))
        except Exception as e:
            self._status(f'Scan error: {type(e).__name__}: {e}')
            return

        self.x_axis = self._make_axis(mass_axis)
        self.dte_signal.emit(DataToExport(name='RGA Spectrum',
                                          data=[DataFromPlugins(name=f'{scan_type} scan ({self.selected_unit})',
                                                                data=[y],
                                                                dim='Data1D',
                                                                labels=[f'{scan_type} ({self.selected_unit})'],
                                                                axes=[self.x_axis])]))

    def stop(self):
        """The RGA scan is blocking and cannot be aborted: it ends by itself."""
        return ''


if __name__ == '__main__':
    main(__file__)
