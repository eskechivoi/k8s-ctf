def build_endpoints(config, instance_id, spec, direct_ports):
    """What a player needs to connect. `direct_ports`: {(service, port, protocol): public port}."""
    result, port = [], f":{config.instance_port}" if config.instance_port else ""
    for item, host in zip(spec["expose"], hosts(config, instance_id, spec)):
        if item["protocol"] == "http":
            result.append({"label": item["label"], "protocol": "http", "url": f"{config.instance_scheme}://{host}{port}/", "host": host, "port": None, "command": None})
        else:
            public, udp = direct_ports[(item["service"], item["port"], item["protocol"])], item["protocol"] == "udp"
            command = f"nc -u {config.tcp_host} {public}" if udp else f"ssh -p {public} usuario@{config.tcp_host}" if item["port"] == 22 else f"nc {config.tcp_host} {public}"
            result.append({"label": item["label"], "protocol": item["protocol"], "url": None, "host": config.tcp_host, "port": public, "command": command})
    return result


def hosts(config, instance_id, spec):
    """Host name per exposed port: the first web one is the instance itself, the rest carry the service name."""
    names, used = [], set()
    for item in spec["expose"]:
        if item["protocol"] != "http":
            names.append(None)
            continue
        label = instance_id if not used else f"{instance_id}-{item['service']}"
        if label in used:
            label = f"{label}-{item['port']}"
        used.add(label)
        names.append(f"{label}.{config.instance_domain}")
    return names
