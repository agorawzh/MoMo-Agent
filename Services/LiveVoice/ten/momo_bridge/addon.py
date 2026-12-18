from ten_runtime import Addon, register_addon_as_extension


@register_addon_as_extension("momo_bridge")
class BridgeAddon(Addon):
    def on_create_instance(self, ten_env, name, context):
        from .extension import Bridge
        ten_env.on_create_instance_done(Bridge(name), context)
