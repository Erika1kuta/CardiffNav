# CardiffNav Raw GNSS RF Data Guide

This HDF5 file contains the Spirent GSS6450 recording from 17 July 2025. It includes the two original packed IQ streams, automatic gain control (AGC) records, and the recorder configuration and scenario files.

[Download `Dataset_250717135306.hdf5` (224.9 GB)](https://drive.google.com/file/d/10RA9Wza-GKRQqBCO0DihJrsEfwGRTBr8/view?usp=drive_link)

## Read IQ samples

Install `h5py` and `numpy`, then run this example from the CardiffNav repository root. It reads the first 100,000 complex samples from slot `0` of `com1`.

```python
import h5py

from tools.convert_spirent_rf import read_iq

with h5py.File("Dataset_250717135306.hdf5", "r") as hdf:
    rf = hdf["RF Recorder"]
    iq = read_iq(rf["Streams/com1"], slot=0, start=0, stop=100_000)
    samples = iq[:, 0] + 1j * iq[:, 1]
```

Choose `Streams/com1` or `Streams/com2` and slot `0` or `1`. `start` and `stop` are sample indices within that slot, with `stop` excluded. The reader returns signed `[I, Q]` pairs with values from −8 to 7.

## File contents

| Path under `RF Recorder` | Contents |
| --- | --- |
| `Streams/com1` and `Streams/com2` | Packed IQ words and the corresponding recorder headers. |
| `Recorded Signals` | Center frequencies and nominal bandwidths for GPS L1, GPS L2, GPS L5, and GLONASS L1. |
| `Automatic Gain Control` | 952 AGC records. The `columns` attribute gives the field names. |
| `Original Sidecars` | The original `.scn`, `.agc`, and `.rc` files. |

## Recording coverage

On 17 July 2025, the RF recorder ran continuously from approximately **13:03 to 13:49 UTC**, covering experimental sequences **01–05**. The corresponding ROS recordings span **13:04:13–13:48:37 UTC**.
