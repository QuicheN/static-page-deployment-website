export async function getServerSideProps() {
  return { props: { now: Date.now() } };
}

export default function Home({ now }) {
  return <h1>Rendered at {now}</h1>;
}
