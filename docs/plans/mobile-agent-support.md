# Mobile device support

Deferred. Basaltwater does not provision mobile SDKs, simulators or device
hosts. T3 owns device streaming and control. [T3 device instructions](https://github.com/pingdotgg/t3code/blob/v0.1.17/docs/user/devices.md)
describe its discovery and leasing model.

A future project needs an operator-authorized disposable host with Android
virtualization or Xcode, verified SSH identity, and explicit device selection.
Discovery can install host tools. Treat installation, reset, lease return and
power operations as separate scoped actions. Preserve personal devices and
data. Keep application build/launch recipes in the consuming repository and
qualify actual native device behavior.
