package local.era.companion;

import android.content.Context;
import android.net.ConnectivityManager;
import android.net.LinkAddress;
import android.net.LinkProperties;
import android.net.Network;
import android.net.NetworkCapabilities;
import android.net.RouteInfo;
import android.net.Uri;
import android.os.Build;
import java.net.InetAddress;
import java.net.UnknownHostException;

/** Exact APK peer for Tailscale. Only the home LAN address can be edited. */
final class Transport {
    private Transport() {}

    private static byte[] ipv4(String value) {
        if (value == null) return null;
        String[] pieces = value.split("\\.", -1);
        if (pieces.length != 4) return null;
        byte[] result = new byte[4];
        for (int i = 0; i < pieces.length; i++) {
            if (!pieces[i].matches("0|[1-9][0-9]{0,2}")) return null;
            int n = Integer.parseInt(pieces[i]);
            if (n > 255) return null;
            result[i] = (byte)n;
        }
        return result;
    }

    static boolean home(String address) {
        byte[] ip = ipv4(address);
        if (ip == null) return false;
        int a = ip[0] & 255, b = ip[1] & 255;
        return a == 10 || (a == 192 && b == 168) || (a == 172 && b >= 16 && b <= 31);
    }

    private static boolean tail(byte[] ip) {
        return ip != null && ip.length == 4 && ip[0] == 100 && ip[1] >= 64 && ip[1] <= 127;
    }

    static final boolean WIFI = home(Home.IP);
    private static final byte[] TARGET = ipv4(Home.TAIL);
    static final boolean TAIL = tail(TARGET);

    static String origin(String address) {
        return "https://" + address + ":" + Home.PORT;
    }

    static boolean allowed(String origin) {
        if (origin == null) return false;
        if (TAIL && origin(Home.TAIL).equals(origin)) return true;
        String address = Uri.parse(origin).getHost();
        return WIFI && home(address) && origin(address).equals(origin);
    }

    // Use the calling app's default network, not the underlying radio or a list
    // of all VPNs. Excluded apps must not send a connection attempt to CGNAT.
    private static Network vpn(ConnectivityManager manager) throws UnknownHostException {
        if (!TAIL || manager == null) return null;
        Network net = manager.getActiveNetwork();
        if (net == null) return null;
        NetworkCapabilities caps = manager.getNetworkCapabilities(net);
        if (caps == null || !caps.hasTransport(NetworkCapabilities.TRANSPORT_VPN)) return null;
        LinkProperties links = manager.getLinkProperties(net);
        if (links == null) return null;
        InetAddress destination = InetAddress.getByAddress(TARGET); // no DNS
        RouteInfo best = null;
        for (RouteInfo route : links.getRoutes()) {
            if (route.matches(destination) && (best == null ||
                    route.getDestination().getPrefixLength() > best.getDestination().getPrefixLength()))
                best = route;
        }
        if (best == null || (Build.VERSION.SDK_INT >= 33 && best.getType() != RouteInfo.RTN_UNICAST))
            return null;
        // A peer/CGNAT split route is sufficient. A generic exit-node route must
        // also belong to a VPN with a tailnet address on its local interface.
        if (best.getDestination().getPrefixLength() >= 10) return net;
        for (LinkAddress local : links.getLinkAddresses())
            if (tail(local.getAddress().getAddress())) return net;
        return null;
    }

    static boolean hasTailRoute(Context context) {
        try {
            ConnectivityManager manager = context.getSystemService(ConnectivityManager.class);
            Network net = vpn(manager);
            return net != null && net.equals(manager.getBoundNetworkForProcess());
        } catch (RuntimeException | UnknownHostException denied) { return false; }
    }

    // The app owns all its connections, including WebView and the call service.
    // Keep the process pinned if the VPN disappears. Its sockets then fail closed.
    // Only an explicit switch back to LAN may clear the binding.
    static boolean select(Context context, boolean useTail) {
        try {
            ConnectivityManager manager = context.getSystemService(ConnectivityManager.class);
            if (manager == null) return false;
            Network current = manager.getBoundNetworkForProcess();
            if (!useTail) return WIFI && (current == null || manager.bindProcessToNetwork(null));
            Network net = vpn(manager);
            return net != null && (net.equals(current) || manager.bindProcessToNetwork(net));
        } catch (RuntimeException | UnknownHostException denied) { return false; }
    }
}
