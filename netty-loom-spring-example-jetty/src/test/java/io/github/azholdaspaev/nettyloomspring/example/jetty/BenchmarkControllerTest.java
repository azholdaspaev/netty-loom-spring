package io.github.azholdaspaev.nettyloomspring.example.jetty;

import io.github.azholdaspaev.nettyloomspring.example.jetty.BenchmarkController.WorkResponse;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.Timeout;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.test.web.server.LocalServerPort;
import org.springframework.http.HttpHeaders;
import org.springframework.http.MediaType;
import org.springframework.http.client.JdkClientHttpRequestFactory;
import org.springframework.security.core.userdetails.UserDetailsService;
import org.springframework.test.web.servlet.client.RestTestClient;

import java.net.HttpCookie;
import java.util.List;
import java.util.concurrent.TimeUnit;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNotEquals;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertTrue;

@SpringBootTest(
    classes = JettyExampleApplication.class,
    webEnvironment = SpringBootTest.WebEnvironment.RANDOM_PORT
)
class BenchmarkControllerTest {

    private static final String SESSION_COOKIE = "JSESSIONID";

    /**
     * Spring Security renders {@code <input name="_csrf" type="hidden" value="..."/>}: {@code type}
     * sits between, so matching {@code name} immediately followed by {@code value} finds nothing.
     */
    private static final Pattern CSRF_INPUT = Pattern.compile("name=\"_csrf\"[^>]*value=\"([^\"]+)\"");

    @LocalServerPort
    private int port;

    @Autowired
    private UserDetailsService userDetailsService;

    private RestTestClient restTestClient;

    @BeforeEach
    void bindClientToServer() {
        /*
         * The JDK client, not the one RestClient detects: Jetty's WebSocket support puts jetty-client
         * on this classpath, RestClient prefers it over the JDK's, and it follows redirects, so every
         * 302 to /login would arrive here as the login page's 200.
         */
        restTestClient = RestTestClient.bindToServer(new JdkClientHttpRequestFactory())
            .baseUrl("http://localhost:" + port)
            .build();
    }

    @Test
    @Timeout(value = 10, unit = TimeUnit.SECONDS)
    void shouldReturnPongFromPing() {
        restTestClient.get().uri("/ping")
            .exchange()
            .expectStatus().isOk()
            .expectBody(String.class).isEqualTo("pong");
    }

    @Test
    @Timeout(value = 10, unit = TimeUnit.SECONDS)
    void shouldReturnJsonFromWorkAfterSimulatedBlockingCall() {
        restTestClient.get().uri("/work")
            .exchange()
            .expectStatus().isOk()
            .expectBody(WorkResponse.class).isEqualTo(new WorkResponse("ok", 50));
    }

    @Test
    @Timeout(value = 10, unit = TimeUnit.SECONDS)
    void shouldRedirectWorkSecuredToLoginWhenUnauthenticated() {
        restTestClient.get().uri("/work-secured")
            .exchange()
            .expectStatus().isFound()
            .expectHeader().valueMatches("Location", ".*/login$");
    }

    @Test
    @Timeout(value = 20, unit = TimeUnit.SECONDS)
    void shouldReturnJsonFromWorkSecuredAfterFormLoginOnRotatedCookie() {
        String postLoginSessionId = logIn();

        /*
         * Twice on the same cookie, not once. The load scenario authenticates a virtual user once and
         * then rides that session for the whole plateau, so a session that authenticates a single
         * request and then lapses would leave every later request redirecting to /login — cheap,
         * fast, and indistinguishable from a win in the aggregate numbers.
         */
        expectWorkSecuredOk(postLoginSessionId);
        expectWorkSecuredOk(postLoginSessionId);
    }

    @Test
    @Timeout(value = 20, unit = TimeUnit.SECONDS)
    void shouldLeaveStoredCredentialAloneOnLogin() {
        // issue #111
        String before = userDetailsService.loadUserByUsername("bench").getPassword();

        logIn();

        assertEquals(before, userDetailsService.loadUserByUsername("bench").getPassword(),
            "a successful login must not re-encode the stored credential");
    }

    /**
     * Returns the rotated post-login session id, not the one the login form was fetched with.
     */
    private String logIn() {
        var loginPage = restTestClient.get().uri("/login")
            .exchange()
            .expectStatus().isOk()
            .expectBody(String.class).returnResult();

        String preLoginSessionId = sessionIdFrom(loginPage.getResponseHeaders());
        /*
         * Asserted, not assumed: if the login page created no session the rotation check below
         * would compare null against an id and pass vacuously.
         */
        assertNotNull(preLoginSessionId, "the login page must create the CSRF-token session");
        String csrfToken = csrfTokenFrom(loginPage.getResponseBody());

        var login = restTestClient.post().uri("/login")
            .header(HttpHeaders.COOKIE, SESSION_COOKIE + "=" + preLoginSessionId)
            .contentType(MediaType.APPLICATION_FORM_URLENCODED)
            .body("username=bench&password=bench&_csrf=" + csrfToken)
            .exchange()
            .expectStatus().isFound()
            .expectBody().returnResult();

        String postLoginSessionId = sessionIdFrom(login.getResponseHeaders());
        assertNotNull(postLoginSessionId, "a successful login must emit a session cookie");
        /*
         * Session-fixation defence (CWE-384). Also load-bearing for the k6 script: the id the VU
         * authenticated with is not the one it must carry afterwards, so a bridge that dropped the
         * rotated cookie would send every subsequent request back to /login.
         */
        assertNotEquals(preLoginSessionId, postLoginSessionId,
            "login must rotate the session id");
        return postLoginSessionId;
    }

    private void expectWorkSecuredOk(String sessionId) {
        restTestClient.get().uri("/work-secured")
            .header(HttpHeaders.COOKIE, SESSION_COOKIE + "=" + sessionId)
            .exchange()
            .expectStatus().isOk()
            .expectBody(WorkResponse.class).isEqualTo(new WorkResponse("ok", 50));
    }

    /**
     * {@code RestTestClient} does not persist cookies across exchanges, so the session cookie is
     * carried by hand — parsed with {@link HttpCookie} rather than a substring split.
     */
    private static String sessionIdFrom(HttpHeaders headers) {
        List<String> setCookies = headers.getOrEmpty(HttpHeaders.SET_COOKIE);
        return setCookies.stream()
            .flatMap(header -> HttpCookie.parse(header).stream())
            .filter(cookie -> cookie.getName().equals(SESSION_COOKIE))
            .map(HttpCookie::getValue)
            .findFirst()
            .orElse(null);
    }

    private static String csrfTokenFrom(String loginPageHtml) {
        assertNotNull(loginPageHtml, "the generated login page must have a body");
        Matcher matcher = CSRF_INPUT.matcher(loginPageHtml);
        assertTrue(matcher.find(), () -> "no CSRF hidden input in the login page: " + loginPageHtml);
        return matcher.group(1);
    }
}
