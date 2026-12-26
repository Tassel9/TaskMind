import mark from '../../design/taskmind-mark.svg'
import './ConversationTurn.css'

export default function AssistantAuthor(): React.JSX.Element {
  return (
    <div className="tm-turn-author">
      <img className="message-assistant__avatar" src={mark} width={20} height={20} alt="" />
      TaskMind
    </div>
  )
}
