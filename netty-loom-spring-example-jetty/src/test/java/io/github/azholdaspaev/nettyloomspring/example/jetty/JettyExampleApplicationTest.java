package io.github.azholdaspaev.nettyloomspring.example.jetty;

import org.eclipse.jetty.server.ServerConnector;
import org.eclipse.jetty.util.thread.VirtualThreadPool;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.Timeout;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.jetty.JettyWebServer;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.web.server.servlet.context.ServletWebServerApplicationContext;

import java.util.concurrent.TimeUnit;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertInstanceOf;

@SpringBootTest(
    classes = JettyExampleApplication.class,
    webEnvironment = SpringBootTest.WebEnvironment.RANDOM_PORT
)
class JettyExampleApplicationTest {

    @Autowired
    private ServletWebServerApplicationContext context;

    @Test
    @Timeout(value = 10, unit = TimeUnit.SECONDS)
    void shouldDispatchOnVirtualThreadsCappedAtTwiceDefaultVus() {
        JettyWebServer webServer = assertInstanceOf(JettyWebServer.class, context.getWebServer());
        VirtualThreadPool pool = assertInstanceOf(VirtualThreadPool.class,
            webServer.getServer().getThreadPool(),
            "spring.threads.virtual.enabled=true must swap Jetty's pool for a VirtualThreadPool");
        assertEquals(20000, pool.getMaxConcurrentTasks(),
            "Boot sizes the VirtualThreadPool's task semaphore from server.jetty.threads.max, default "
                + "200: left there, Jetty+VT runs 200 of the benchmark's 10,000 requests at a time");
    }

    @Test
    @Timeout(value = 10, unit = TimeUnit.SECONDS)
    void shouldListenWithNettyTargetsDefaultBacklog() {
        JettyWebServer webServer = assertInstanceOf(JettyWebServer.class, context.getWebServer());
        ServerConnector connector = assertInstanceOf(ServerConnector.class,
            webServer.getServer().getConnectors()[0]);
        assertEquals(128, connector.getAcceptQueueSize(),
            "Jetty's default of 0 binds with the JDK's backlog of 50, under the Netty target's 128");
    }
}
