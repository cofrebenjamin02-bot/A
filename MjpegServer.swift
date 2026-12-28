import Foundation
import Network

/// Servidor MJPEG minimo. Por defecto escucha SOLO en la interfaz local (loopback): el PC llega por el
/// cable USB (usbmux) y nadie mas puede conectarse por Wi-Fi.
final class MjpegServer {
    private final class Client {
        let connection: NWConnection
        var ready = false
        var sending = false
        init(_ c: NWConnection) { connection = c }
    }

    private let port: NWEndpoint.Port
    private let key: String
    private let loopbackOnly: Bool
    private var listener: NWListener?
    private let queue = DispatchQueue(label: "mjpeg.server")
    private var clients: [ObjectIdentifier: Client] = [:]

    private let lock = NSLock()
    private var readyCount = 0

    var onClientsChanged: ((Int) -> Void)?
    var onQuality: ((Double) -> Void)?
    var onFps: ((Int) -> Void)?
    var onResolution: ((String) -> Void)?

    init(port: UInt16, key: String, loopbackOnly: Bool = true) {
        self.port = NWEndpoint.Port(rawValue: port)!
        self.key = key
        self.loopbackOnly = loopbackOnly
    }

    var hasClients: Bool {
        lock.lock(); defer { lock.unlock() }
        return readyCount > 0
    }

    func start() throws {
        let params = NWParameters.tcp
        params.allowLocalEndpointReuse = true
        if loopbackOnly { params.requiredInterfaceType = .loopback }
        let l = try NWListener(using: params, on: port)
        l.newConnectionHandler = { [weak self] conn in self?.accept(conn) }
        l.start(queue: queue)
        listener = l
    }

    func stop() {
        listener?.cancel()
        queue.async {
            self.clients.values.forEach { $0.connection.cancel() }
            self.clients.removeAll()
            self.updateCount()
        }
    }

    // MARK: conexion
    private func accept(_ conn: NWConnection) {
        let client = Client(conn)
        let id = ObjectIdentifier(client)
        clients[id] = client
        conn.stateUpdateHandler = { [weak self] state in
            switch state {
            case .failed, .cancelled: self?.remove(id)
            default: break
            }
        }
        conn.start(queue: queue)
        receiveRequest(client, id: id, buffer: Data())
    }

    private func receiveRequest(_ client: Client, id: ObjectIdentifier, buffer: Data) {
        client.connection.receive(minimumIncompleteLength: 1, maximumLength: 4096) { [weak self] data, _, isComplete, error in
            guard let self = self else { return }
            if error != nil || (isComplete && data == nil) { self.remove(id); return }
            var buf = buffer
            if let d = data { buf.append(d) }
            if let range = buf.range(of: Data("\r\n\r\n".utf8)) {
                let head = String(decoding: buf[..<range.lowerBound], as: UTF8.self)
                self.respond(client, id: id, request: head)
            } else if buf.count > 8192 {
                self.remove(id)
            } else {
                self.receiveRequest(client, id: id, buffer: buf)
            }
        }
    }

    private func respond(_ client: Client, id: ObjectIdentifier, request: String) {
        let firstLine = request.components(separatedBy: "\r\n").first ?? ""
        // En modo cable (loopback) no hace falta clave; en modo red si.
        guard loopbackOnly || firstLine.contains("key=\(key)") else {
            let body = "HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            client.connection.send(content: Data(body.utf8),
                                   completion: .contentProcessed { [weak self] _ in self?.remove(id) })
            return
        }
        if let qs = MjpegServer.queryValue("q", in: firstLine), let q = Double(qs) {
            let clamped = min(max(q, 0.3), 1.0)
            DispatchQueue.main.async { self.onQuality?(clamped) }
        }
        if let fs = MjpegServer.queryValue("fps", in: firstLine), let f = Int(fs) {
            let clampedFps = min(max(f, 5), 60)
            DispatchQueue.main.async { self.onFps?(clampedFps) }
        }
        if let r = MjpegServer.queryValue("res", in: firstLine) {
            DispatchQueue.main.async { self.onResolution?(r.lowercased()) }
        }
        let head = "HTTP/1.1 200 OK\r\nContent-Type: multipart/x-mixed-replace; boundary=frame\r\nCache-Control: no-cache\r\nConnection: close\r\n\r\n"
        client.connection.send(content: Data(head.utf8), completion: .contentProcessed { [weak self] err in
            guard let self = self else { return }
            if err != nil { self.remove(id) } else { client.ready = true; self.updateCount() }
        })
    }

    private func remove(_ id: ObjectIdentifier) {
        queue.async {
            if let c = self.clients.removeValue(forKey: id) { c.connection.cancel() }
            self.updateCount()
        }
    }

    private func updateCount() {
        let n = clients.values.filter { $0.ready }.count
        lock.lock(); readyCount = n; lock.unlock()
        DispatchQueue.main.async { self.onClientsChanged?(n) }
    }

    // MARK: publicar cuadros
    func publish(jpeg: Data, rotation: Int) {
        queue.async {
            let part = "--frame\r\nContent-Type: image/jpeg\r\nContent-Length: \(jpeg.count)\r\nX-Rotation: \(rotation)\r\n\r\n"
            var payload = Data(part.utf8)
            payload.append(jpeg)
            payload.append(Data("\r\n".utf8))
            for (id, c) in self.clients where c.ready && !c.sending {
                c.sending = true
                c.connection.send(content: payload, completion: .contentProcessed { [weak self] err in
                    c.sending = false
                    if err != nil { self?.remove(id) }
                })
            }
        }
    }

    /// Lee un parametro de la linea de peticion, p. ej. "GET /video?key=1&q=0.9 HTTP/1.1"
    private static func queryValue(_ name: String, in requestLine: String) -> String? {
        let parts = requestLine.split(separator: " ")
        guard parts.count >= 2, let qIndex = parts[1].firstIndex(of: "?") else { return nil }
        let query = parts[1][parts[1].index(after: qIndex)...]
        for pair in query.split(separator: "&") {
            let kv = pair.split(separator: "=", maxSplits: 1)
            if kv.count == 2 && String(kv[0]) == name { return String(kv[1]) }
        }
        return nil
    }
}
